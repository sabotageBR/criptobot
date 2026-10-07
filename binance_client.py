"""
Cliente REST para a API v3 da Binance — endurecido para produção.

Mudanças críticas vs. versão anterior:
  • _assinar() faz COPY do dict (não muta) + adiciona recvWindow.
  • Todas as chamadas têm retry com backoff exponencial para 5xx/timeout.
  • Rate limit awareness: parser do X-MBX-USED-WEIGHT-1M com auto-sleep.
  • Circuit breaker: após N falhas consecutivas, levanta exceção fatal.
  • criar_ordem() aceita newClientOrderId pra idempotência.
"""
import hashlib
import hmac
import threading
import time
from typing import Any, Optional
from urllib.parse import urlencode

import requests

import config
from exchange_client import ExchangeClient
from logger import get_logger
from binance_websocket import BinanceTickerWS

log = get_logger("binance")

BASE_URL = "https://api.binance.com"

# Limites Binance Spot (https://binance-docs.github.io/apidocs/spot/en/#limits)
WEIGHT_LIMIT_PER_MINUTE = 1200
WEIGHT_SLEEP_THRESHOLD  = 0.80   # se passar 80%, dorme

MAX_RETRIES        = 3
BACKOFF_BASE_SEG   = 1.5

# Circuit breaker: após N falhas em sequência, para de tentar
CIRCUIT_BREAKER_THRESHOLD = 10


class CircuitBreakerOpenError(Exception):
    """Erro fatal: muitas falhas em sequência. Bot deve parar."""


class BinanceClient(ExchangeClient):
    """Wrapper autenticado para a API Spot v3 da Binance, hardened."""

    def __init__(self):
        self.base_url  = BASE_URL
        self.api_key   = config.BINANCE_API_KEY
        self.secret    = config.BINANCE_API_SECRET
        self.session   = requests.Session()
        self.session.headers.update({
            "X-MBX-APIKEY": self.api_key,
            "Content-Type": "application/x-www-form-urlencoded",
        })
        self._falhas_consecutivas = 0
        self._lock_assinar = threading.Lock()  # protege HMAC + cópia de dict

        # WebSocket de ticker em tempo real (opcional). Iniciado lazy na 1ª
        # chamada — assim quem só instancia o cliente pra REST não paga overhead.
        self._ws: Optional[BinanceTickerWS] = None

    # ── WebSocket lifecycle ───────────────────────────────────────────────────

    def iniciar_websocket(self, par: str = config.PAR) -> None:
        """Inicia stream de ticker em tempo real. Idempotente."""
        if not getattr(config, "USAR_WEBSOCKET", True):
            return
        if self._ws is None:
            self._ws = BinanceTickerWS(par=par)
            self._ws.start()

    def parar_websocket(self) -> None:
        if self._ws is not None:
            self._ws.stop()
            self._ws = None

    # ── Autenticação ──────────────────────────────────────────────────────────

    def _assinar(self, params: dict) -> dict:
        """
        Assina o request. RETORNA UM NOVO DICT (não muta o original).
        Adiciona recvWindow=5000 (latência tolerada pela Binance).
        Thread-safe via lock.
        """
        with self._lock_assinar:
            p = dict(params)               # COPY defensiva — evita race condition
            p["timestamp"]  = int(time.time() * 1000)
            p["recvWindow"] = 5000
            query = urlencode(p)
            p["signature"] = hmac.new(
                self.secret.encode("utf-8"),
                query.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            return p

    # ── Rate limit + circuit breaker ──────────────────────────────────────────

    def _processar_rate_limit(self, resp: requests.Response):
        """Lê o header e dorme se passar do threshold."""
        used = resp.headers.get("X-MBX-USED-WEIGHT-1M") or resp.headers.get("X-MBX-USED-WEIGHT")
        if not used:
            return
        try:
            usado = int(used)
        except ValueError:
            return
        if usado > WEIGHT_LIMIT_PER_MINUTE * WEIGHT_SLEEP_THRESHOLD:
            sleep_seg = max(2, 60 - (time.time() % 60))
            log.warning("⚠️ Rate limit %d/%d (%.0f%%). Pausando %ds.",
                        usado, WEIGHT_LIMIT_PER_MINUTE, usado/WEIGHT_LIMIT_PER_MINUTE*100, sleep_seg)
            time.sleep(sleep_seg)

    def _circuit_breaker_check(self):
        if self._falhas_consecutivas >= CIRCUIT_BREAKER_THRESHOLD:
            raise CircuitBreakerOpenError(
                f"Circuit breaker ABERTO: {self._falhas_consecutivas} falhas consecutivas. "
                "Bot deve pausar e investigar."
            )

    # ── Métodos HTTP internos com retry ───────────────────────────────────────

    def _request(self, metodo: str, caminho: str, params: Optional[dict] = None,
                 auth: bool = False, data_in_body: bool = False) -> Any:
        self._circuit_breaker_check()
        url = self.base_url + caminho

        for tentativa in range(MAX_RETRIES):
            try:
                p = self._assinar(params or {}) if auth else (params or {})
                if metodo == "GET":
                    resp = self.session.get(url, params=p, timeout=10)
                elif metodo == "POST":
                    resp = self.session.post(url, data=urlencode(p) if data_in_body else None,
                                              params=None if data_in_body else p, timeout=10)
                elif metodo == "DELETE":
                    resp = self.session.delete(url, params=p, timeout=10)
                else:
                    raise ValueError(f"Método desconhecido: {metodo}")

                self._processar_rate_limit(resp)

                # 429/418 = rate limit, respeita Retry-After
                if resp.status_code in (429, 418):
                    retry_after = int(resp.headers.get("Retry-After", 60))
                    log.warning("⏳ Rate limited (%d). Sleeping %ds.", resp.status_code, retry_after)
                    time.sleep(retry_after)
                    continue

                # 5xx = retry com backoff
                if 500 <= resp.status_code < 600:
                    log.warning("Server error %d em %s, retry %d/%d",
                                resp.status_code, caminho, tentativa+1, MAX_RETRIES)
                    time.sleep(BACKOFF_BASE_SEG * (2 ** tentativa))
                    continue

                resp.raise_for_status()
                self._falhas_consecutivas = 0  # sucesso reseta contador
                return resp.json()

            except requests.Timeout:
                log.warning("Timeout em %s %s — retry %d/%d", metodo, caminho, tentativa+1, MAX_RETRIES)
                time.sleep(BACKOFF_BASE_SEG * (2 ** tentativa))
            except requests.ConnectionError as exc:
                log.warning("ConnectionError em %s: %s — retry %d/%d",
                            caminho, exc, tentativa+1, MAX_RETRIES)
                time.sleep(BACKOFF_BASE_SEG * (2 ** tentativa))
            except requests.RequestException as exc:
                body = exc.response.text if exc.response is not None else ""
                log.error("%s %s falhou: %s | %s", metodo, caminho, exc, body[:300])
                self._falhas_consecutivas += 1
                raise

        # Esgotou retries
        self._falhas_consecutivas += 1
        raise requests.RequestException(f"{metodo} {caminho} falhou após {MAX_RETRIES} tentativas")

    def _get(self, caminho: str, params: Optional[dict] = None, auth: bool = False) -> Any:
        return self._request("GET", caminho, params, auth=auth)

    def _post(self, caminho: str, params: dict) -> Any:
        return self._request("POST", caminho, params, auth=True, data_in_body=True)

    def _delete(self, caminho: str, params: dict) -> Any:
        return self._request("DELETE", caminho, params, auth=True)

    # ── Endpoints públicos ────────────────────────────────────────────────────

    def ticker(self, par: str = config.PAR) -> dict:
        """Retorna preço atual e variação 24h (formato normalizado).

        Preferência: snapshot do WebSocket (latência ~ms, sem custo de rate
        limit). Fallback automático para REST se WS desligado, sem dado fresco
        ou par diferente do subscrito.
        """
        if self._ws is not None and par.upper() == config.PAR.upper():
            snap = self._ws.snapshot()
            if snap is not None:
                return snap

        raw = self._get("/api/v3/ticker/24hr", params={"symbol": par.upper()})
        return {
            "last_price":       raw.get("lastPrice", "0"),
            "open":             raw.get("openPrice", "0"),
            "high":             raw.get("highPrice", "0"),
            "low":              raw.get("lowPrice", "0"),
            "volume":           raw.get("volume", "0"),
            "price_change_pct": raw.get("priceChangePercent", "0"),
            "ask":              raw.get("askPrice", "0"),
            "bid":              raw.get("bidPrice", "0"),
        }

    def candles(
        self,
        par: str = config.PAR,
        intervalo: str = config.CANDLE_INTERVALO,
        limite: int = config.CANDLES_LIMIT,
    ) -> list:
        """
        Retorna velas OHLCV no mesmo formato de 11 campos da Foxbit/Binance:
        [open_time, open, high, low, close, close_time, base_vol, quote_vol,
         trades, taker_base, taker_quote]
        """
        return self._get("/api/v3/klines", params={
            "symbol":   par.upper(),
            "interval": intervalo,
            "limit":    limite,
        })

    # ── Endpoints privados ────────────────────────────────────────────────────

    def saldo(self) -> list[dict]:
        """Retorna saldo de todas as moedas (apenas saldo > 0)."""
        raw = self._get("/api/v3/account", auth=True)
        balances = raw.get("balances", [])
        # Normaliza para o mesmo formato do FoxbitClient
        return [
            {
                "currency_symbol":   b["asset"].lower(),
                "balance_available": b["free"],
                "balance_locked":    b["locked"],
                "balance":           str(float(b["free"]) + float(b["locked"])),
            }
            for b in balances
            if float(b["free"]) + float(b["locked"]) > 0
        ]

    def saldo_moeda(self, moeda: str) -> float:
        """Retorna saldo disponível de uma moeda específica (ex: 'BRL', 'BTC')."""
        for item in self.saldo():
            if item["currency_symbol"].upper() == moeda.upper():
                return float(item["balance_available"])
        return 0.0

    def criar_ordem(
        self,
        lado: str,
        tipo: str = "MARKET",
        quantidade_quote: Optional[float] = None,
        quantidade_base: Optional[float] = None,
        preco: Optional[float] = None,
        par: str = config.PAR,
        client_order_id: Optional[str] = None,
    ) -> dict:
        """
        Cria uma ordem na Binance com idempotência via newClientOrderId.

        Para compra market: quantidade_quote (BRL) → quoteOrderQty.
        Para venda market:  quantidade_base  (BTC) → quantity.

        Se client_order_id não for fornecido, gera um único determinístico baseado
        em time + uuid. Se o cliente reenviar a mesma ordem com mesmo ID, a
        Binance rejeita com -2010 (Duplicate Client Order ID) — exatamente o
        comportamento desejado pra evitar ordens duplicadas em retries.
        """
        if config.MODO_SIMULACAO:
            log.warning(
                "[SIMULAÇÃO] Binance | Ordem %s %s | quote=%s BRL | base=%s BTC | preço=%s",
                lado, tipo, quantidade_quote, quantidade_base, preco,
            )
            return {"simulado": True, "lado": lado, "tipo": tipo}

        if client_order_id is None:
            import uuid
            client_order_id = f"cb_{int(time.time()*1000)}_{uuid.uuid4().hex[:10]}"

        params: dict = {
            "symbol":            par.upper(),
            "side":              lado,
            "type":              tipo,
            "newClientOrderId":  client_order_id,
        }
        if quantidade_quote is not None:
            params["quoteOrderQty"] = f"{quantidade_quote:.2f}"
        if quantidade_base is not None:
            params["quantity"] = f"{quantidade_base:.8f}"
        if preco is not None:
            params["price"] = str(round(preco, 2))
            params["timeInForce"] = "GTC"

        try:
            return self._post("/api/v3/order", params)
        except requests.HTTPError as e:
            # -2010 = Duplicate Client Order ID. Se o ID foi reutilizado, retry seguro.
            body = e.response.text if e.response is not None else ""
            if "-2010" in body and "Duplicate" in body:
                log.warning("Ordem duplicada detectada (ID %s). Buscando estado real.",
                            client_order_id)
                try:
                    return self._get("/api/v3/order",
                                     params={"symbol": par.upper(),
                                             "origClientOrderId": client_order_id},
                                     auth=True)
                except Exception:
                    pass
            raise

    def min_notional(self, par: str = config.PAR) -> float:
        """
        Consulta /api/v3/exchangeInfo e extrai o filtro MIN_NOTIONAL do par.
        Retorna o valor mínimo em BRL por ordem. Fallback: 10.0.
        """
        try:
            info = self._get("/api/v3/exchangeInfo", params={"symbol": par.upper()})
            for symbol_info in info.get("symbols", []):
                if symbol_info.get("symbol") == par.upper():
                    for f in symbol_info.get("filters", []):
                        if f.get("filterType") in ("MIN_NOTIONAL", "NOTIONAL"):
                            return float(f.get("minNotional", f.get("minVal", 10.0)))
        except Exception as exc:
            log.warning("Não foi possível buscar min_notional da Binance: %s", exc)
        return 10.0

    def extrair_valores_ordem(self, resultado: dict, lado: str) -> dict:
        """Extrai BTC e BRL reais executados do retorno da Binance."""
        if resultado.get("simulado"):
            return {"btc": 0.0, "brl": 0.0, "real": False}
        btc = float(resultado.get("executedQty") or 0)
        brl = float(resultado.get("cummulativeQuoteQty") or 0)
        status = resultado.get("status", "?")
        if btc > 0 and brl > 0:
            return {"btc": btc, "brl": brl, "real": True}
        # Edge case real → log explícito pra não passar despercebido
        log.error(
            "Ordem %s sem valores executados (status=%s, executedQty=%s, cummQty=%s). "
            "Pode indicar rejeição parcial ou erro de API.",
            lado, status, resultado.get("executedQty"), resultado.get("cummulativeQuoteQty"),
        )
        return {"btc": 0.0, "brl": 0.0, "real": False}

    def historico_depositos(
        self,
        coin: Optional[str] = None,
        startTime: Optional[int] = None,
        endTime: Optional[int] = None,
        status: Optional[int] = None,
        limit: int = 1000,
    ) -> list[dict]:
        """
        Lista depósitos do usuário via /sapi/v1/capital/deposit/hisrec.

        - coin: filtra por asset (ex: 'BRL', 'BTC'). None = todos.
        - startTime / endTime: timestamps em ms. Útil pra incremental.
        - status: 0=pendente, 6=creditado sem saque, 1=success. None = todos.
        - limit: máx 1000 (default Binance).

        Retorna lista de dicts com: amount (str), coin, network, status (int),
        address, txId, insertTime (ms), transferType, confirmTimes, walletType.
        """
        params: dict = {"limit": min(int(limit), 1000)}
        if coin is not None:
            params["coin"] = coin
        if startTime is not None:
            params["startTime"] = int(startTime)
        if endTime is not None:
            params["endTime"] = int(endTime)
        if status is not None:
            params["status"] = int(status)
        try:
            return self._get("/sapi/v1/capital/deposit/hisrec",
                             params=params, auth=True)
        except Exception as exc:
            log.warning("historico_depositos falhou: %s", exc)
            return []

    def historico_saques(
        self,
        coin: Optional[str] = None,
        startTime: Optional[int] = None,
        endTime: Optional[int] = None,
        status: Optional[int] = None,
        limit: int = 1000,
    ) -> list[dict]:
        """
        Lista saques via /sapi/v1/capital/withdraw/history.

        ATENÇÃO: o campo `applyTime` vem como string ("2026-05-14 21:30:00"),
        diferente de `insertTime` (depósitos, em ms). Quem consumir converte.

        Status: 0=email enviado, 1=cancelado, 2=aguardando aprovação,
        3=rejeitado, 4=processando, 5=falhou, 6=concluído. Default: todos.
        """
        params: dict = {"limit": min(int(limit), 1000)}
        if coin is not None:
            params["coin"] = coin
        if startTime is not None:
            params["startTime"] = int(startTime)
        if endTime is not None:
            params["endTime"] = int(endTime)
        if status is not None:
            params["status"] = int(status)
        try:
            return self._get("/sapi/v1/capital/withdraw/history",
                             params=params, auth=True)
        except Exception as exc:
            log.warning("historico_saques falhou: %s", exc)
            return []

    def listar_ordens(self, par: str = config.PAR) -> list[dict]:
        return self._get("/api/v3/openOrders", params={"symbol": par.upper()}, auth=True)

    # ── Gestão de ordens LIMIT (cancelamento e status) ────────────────────────

    def cancelar_ordem(self, order_id: str, par: str = config.PAR) -> dict:
        if config.MODO_SIMULACAO:
            log.warning("[SIMULAÇÃO] Cancelar ordem %s em %s", order_id, par)
            return {"simulado": True, "status": "CANCELED"}
        return self._delete("/api/v3/order", {"symbol": par.upper(), "orderId": int(order_id)})

    def consultar_ordem(self, order_id: str, par: str = config.PAR) -> dict:
        if config.MODO_SIMULACAO:
            return {"status": "FILLED", "btc_executado": 0.0, "brl_executado": 0.0, "preco_medio": 0.0}

        raw = self._get("/api/v3/order",
                        params={"symbol": par.upper(), "orderId": int(order_id)},
                        auth=True)
        btc = float(raw.get("executedQty") or 0)
        brl = float(raw.get("cummulativeQuoteQty") or 0)
        preco_medio = brl / btc if btc > 0 else 0.0
        return {
            "status":        raw.get("status", "UNKNOWN"),
            "btc_executado": btc,
            "brl_executado": brl,
            "preco_medio":   preco_medio,
            "raw":           raw,
        }

    def tick_size(self, par: str = config.PAR) -> float:
        """Tamanho mínimo de tick para o preço — necessário em ordens LIMIT."""
        try:
            info = self._get("/api/v3/exchangeInfo", params={"symbol": par.upper()})
            for s in info.get("symbols", []):
                if s.get("symbol") == par.upper():
                    for f in s.get("filters", []):
                        if f.get("filterType") == "PRICE_FILTER":
                            return float(f.get("tickSize", 0.01))
        except Exception as exc:
            log.warning("Não foi possível obter tick_size: %s", exc)
        return 1.0  # BTCBRL: tick típico R$1
