"""
Cliente WebSocket da Binance — stream de ticker em tempo real.

Conecta em `wss://stream.binance.com:9443/ws/<symbol>@ticker` e mantém um
snapshot do último ticker recebido em cache thread-safe. O BinanceClient
consulta esse cache em ticker(); se estiver fresco (idade < TTL) usa, senão
faz fallback para REST.

Reconexão automática com backoff exponencial. Pode ser desligado por config.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Optional

import websocket  # do pacote websocket-client

from logger import get_logger

log = get_logger("binance.ws")

WS_BASE = "wss://stream.binance.com:9443/ws"

# Idade máxima do snapshot pra ser considerado fresco (segundos).
# Ticker da Binance publica a cada ~1s; 10s já cobre qualquer hiccup curto.
TICKER_TTL_SEG = 10.0

BACKOFF_INICIAL_SEG = 1.0
BACKOFF_MAX_SEG     = 60.0


class BinanceTickerWS:
    """Stream do canal <symbol>@ticker da Binance Spot.

    Roda em thread daemon. Métodos públicos:
      • start()              — conecta e inicia thread (idempotente)
      • stop()               — fecha socket e encerra thread
      • snapshot()           — retorna dict normalizado ou None se sem dado fresco
      • idade_segundos()     — quão velho está o último update
    """

    def __init__(self, par: str = "BTCBRL"):
        self.par = par.lower()
        self.url = f"{WS_BASE}/{self.par}@ticker"
        self._ws: Optional[websocket.WebSocketApp] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._data: Optional[dict] = None
        self._ultimo_update: float = 0.0
        self._rodando = False
        self._backoff = BACKOFF_INICIAL_SEG

    # ── API pública ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._rodando:
            return
        self._rodando = True
        self._thread = threading.Thread(target=self._run_loop, name="binance-ws", daemon=True)
        self._thread.start()
        log.info("🌐 WebSocket Binance iniciado: %s", self.url)

    def stop(self) -> None:
        self._rodando = False
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            pass

    def snapshot(self) -> Optional[dict]:
        """Retorna o último ticker normalizado se fresco; senão None."""
        with self._lock:
            if self._data is None:
                return None
            if time.time() - self._ultimo_update > TICKER_TTL_SEG:
                return None
            return dict(self._data)

    def idade_segundos(self) -> float:
        with self._lock:
            if self._ultimo_update <= 0:
                return float("inf")
            return time.time() - self._ultimo_update

    # ── Loop de conexão com reconexão ──────────────────────────────────────────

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
                # ping interno do WebSocketApp pra manter conexão viva
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                log.warning("WS run_forever falhou: %s", exc)

            if not self._rodando:
                break

            # backoff exponencial até MAX
            log.warning("WS desconectado — reconectando em %.1fs", self._backoff)
            time.sleep(self._backoff)
            self._backoff = min(self._backoff * 2, BACKOFF_MAX_SEG)

    # ── Callbacks do websocket-client ──────────────────────────────────────────

    def _on_open(self, _ws) -> None:
        log.info("WS conectado a %s", self.par.upper())
        self._backoff = BACKOFF_INICIAL_SEG  # reset

    def _on_message(self, _ws, message: str) -> None:
        try:
            raw = json.loads(message)
        except Exception:
            return
        # Evento 24hrTicker — payload completo
        if raw.get("e") != "24hrTicker":
            return
        normalizado = {
            "last_price":       raw.get("c", "0"),
            "open":             raw.get("o", "0"),
            "high":             raw.get("h", "0"),
            "low":              raw.get("l", "0"),
            "volume":           raw.get("v", "0"),
            "price_change_pct": raw.get("P", "0"),
            "ask":              raw.get("a", "0"),
            "bid":              raw.get("b", "0"),
        }
        with self._lock:
            self._data = normalizado
            self._ultimo_update = time.time()

    def _on_error(self, _ws, error) -> None:
        log.warning("WS erro: %s", error)

    def _on_close(self, _ws, status_code, msg) -> None:
        if self._rodando:
            log.warning("WS fechado (code=%s msg=%s)", status_code, msg)
