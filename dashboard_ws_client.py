"""
Cliente WebSocket do dashboard — conecta no servidor interno do bot
(`ws://BOT_WS_HOST:BOT_WS_PORT`) e mantém um cache em memória dos últimos
eventos publicados (ticker, estado, sinal, compra, venda, ciclo).

Roda em thread daemon. Auto-reconecta com backoff exponencial se o bot
estiver fora do ar — sem isso o dashboard só perderia atualizações em
tempo real e ainda cairia em fallbacks (REST/SQLite).
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional

import websocket  # do pacote websocket-client (já usado pelo bot)

from logger import get_logger

log = get_logger("dashboard.ws")

BACKOFF_INICIAL_SEG = 1.0
BACKOFF_MAX_SEG     = 30.0


class BotWSClient:
    """Cliente do servidor WS interno do bot."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765):
        self.url = f"ws://{host}:{port}"
        self._ws: Optional[websocket.WebSocketApp] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = {}      # último valor de cada tipo
        self._idade: dict[str, float] = {}    # timestamp do último update
        self._conectado = False
        self._rodando = False
        self._backoff = BACKOFF_INICIAL_SEG
        # Callback opcional pra notificar o dashboard (ex: re-renderizar)
        self._on_update = None

    # ── API pública ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._rodando:
            return
        self._rodando = True
        self._thread = threading.Thread(target=self._run_loop, name="dashboard-ws-client", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._rodando = False
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            pass

    def conectado(self) -> bool:
        return self._conectado

    def get(self, event_type: str) -> Optional[Any]:
        """Retorna o último payload recebido pra um tipo de evento (ou None)."""
        with self._lock:
            return self._cache.get(event_type)

    def idade_segundos(self, event_type: str) -> float:
        with self._lock:
            t = self._idade.get(event_type)
            return float("inf") if t is None else time.time() - t

    def set_on_update(self, callback) -> None:
        """callback(event_type) chamado quando um novo evento chega.
        Útil pra acordar o loop de render do dashboard."""
        self._on_update = callback

    def send_cmd(self, cmd: str, **payload) -> bool:
        """Envia comando ao bot. Retorna True se aparentou ter ido pelo socket.
        Não bloqueia; em desconexão retorna False silenciosamente.
        """
        if not self._conectado or self._ws is None:
            return False
        try:
            msg = json.dumps({"cmd": cmd, **payload})
            self._ws.send(msg)
            return True
        except Exception:
            return False

    # ── Loop com reconexão automática ─────────────────────────────────────────

    def _run_loop(self) -> None:
        while self._rodando:
            try:
                self._ws = websocket.WebSocketApp(
                    self.url,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_error=self._on_error,
                    on_close=self._on_close,
                )
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                log.debug("WS client run_forever falhou: %s", exc)

            self._conectado = False
            if not self._rodando:
                break
            # Espera reconectando — log só em DEBUG pra não poluir
            log.debug("WS bot indisponível — retry em %.1fs", self._backoff)
            time.sleep(self._backoff)
            self._backoff = min(self._backoff * 2, BACKOFF_MAX_SEG)

    # ── Callbacks ──────────────────────────────────────────────────────────────

    def _on_open(self, _ws) -> None:
        self._conectado = True
        self._backoff = BACKOFF_INICIAL_SEG
        log.info("Dashboard conectado ao bot via WS: %s", self.url)

    def _on_message(self, _ws, message: str) -> None:
        try:
            raw = json.loads(message)
        except Exception:
            return
        tipo  = raw.get("type")
        dados = raw.get("data")
        if not tipo:
            return
        agora = time.time()

        # Snapshot inicial: vários eventos em um só payload
        if tipo == "snapshot" and isinstance(dados, dict):
            with self._lock:
                for k, v in dados.items():
                    self._cache[k] = v
                    self._idade[k] = agora
            if self._on_update:
                try:
                    self._on_update("snapshot")
                except Exception:
                    pass
            return

        # Evento individual
        with self._lock:
            self._cache[tipo] = dados
            self._idade[tipo] = agora
        if self._on_update:
            try:
                self._on_update(tipo)
            except Exception:
                pass

    def _on_error(self, _ws, error) -> None:
        log.debug("WS client erro: %s", error)

    def _on_close(self, _ws, _code, _msg) -> None:
        self._conectado = False
