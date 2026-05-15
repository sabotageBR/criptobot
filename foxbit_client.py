"""
Cliente REST para a API v3 da Foxbit.
Documentação: https://docs.foxbit.com.br/rest/v3/
"""
import hashlib
import hmac
import time
import json
from typing import Any, Optional

import requests

import config
from exchange_client import ExchangeClient
from logger import get_logger

log = get_logger("foxbit")


class FoxbitClient(ExchangeClient):
    """Wrapper autenticado para a API REST v3 da Foxbit."""

    def __init__(self):
        self.base_url = config.BASE_URL
        self.api_key  = config.API_KEY
        self.secret   = config.API_SECRET
        self.session  = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    # ── Autenticação ──────────────────────────────────────────────────────────

    def _assinatura(
        self,
        timestamp: str,
        metodo: str,
        caminho: str,
        query: str = "",
        corpo: str = "",
    ) -> str:
        """Gera a assinatura HMAC-SHA256 conforme spec da Foxbit."""
        # A assinatura usa o path completo incluindo "/rest/v3"
        path_completo = "/rest/v3" + caminho
        prehash = timestamp + metodo.upper() + path_completo + query + corpo
        return hmac.new(
            self.secret.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _headers_auth(
        self,
        metodo: str,
        caminho: str,
        query: str = "",
        corpo: str = "",
    ) -> dict:
        ts = str(int(time.time() * 1000))
        sig = self._assinatura(ts, metodo, caminho, query, corpo)
        return {
            "X-FB-ACCESS-KEY":       self.api_key,
            "X-FB-ACCESS-TIMESTAMP": ts,
            "X-FB-ACCESS-SIGNATURE": sig,
        }

    # ── Métodos HTTP internos ─────────────────────────────────────────────────

    def _get(self, caminho: str, params: Optional[dict] = None, auth: bool = False) -> Any:
        query = ""
        if params:
            query = "?" + "&".join(f"{k}={v}" for k, v in params.items())

        url = self.base_url + caminho
        headers = self._headers_auth("GET", caminho, query) if auth else {}
        try:
            resp = self.session.get(url, params=params, headers=headers, timeout=10)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            log.error("GET %s falhou: %s", caminho, exc)
            raise

    def _post(self, caminho: str, dados: dict) -> Any:
        corpo = json.dumps(dados, separators=(",", ":"))
        headers = self._headers_auth("POST", caminho, "", corpo)
        url = self.base_url + caminho
        try:
            resp = self.session.post(url, data=corpo, headers=headers, timeout=10)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            log.error("POST %s falhou: %s | body=%s", caminho, exc, corpo)
            raise

    # ── Endpoints públicos ────────────────────────────────────────────────────

    def ticker(self, par: str = config.PAR) -> dict:
        """Retorna preço atual e variação 24h (formato normalizado)."""
        raw = self._get(f"/markets/{par}/ticker/24hr")
        # API retorna {"data": [{...}]} — normaliza para acesso direto
        if isinstance(raw, dict) and "data" in raw:
            item = raw["data"][0] if raw["data"] else {}
            return {
                "last_price":      item.get("last_trade", {}).get("price", "0"),
                "open":            item.get("rolling_24h", {}).get("open", "0"),
                "high":            item.get("rolling_24h", {}).get("high", "0"),
                "low":             item.get("rolling_24h", {}).get("low", "0"),
                "volume":          item.get("rolling_24h", {}).get("volume", "0"),
                "price_change_pct":item.get("rolling_24h", {}).get("price_change_percent", "0"),
                "ask":             item.get("best", {}).get("ask", {}).get("price", "0"),
                "bid":             item.get("best", {}).get("bid", {}).get("price", "0"),
            }
        return raw

    def candles(
        self,
        par: str = config.PAR,
        intervalo: str = config.CANDLE_INTERVALO,
        limite: int = config.CANDLES_LIMIT,
    ) -> list[dict]:
        """Retorna velas OHLCV. intervalo: 1m, 5m, 15m, 1h, 4h, 1d"""
        dados = self._get(
            f"/markets/{par}/candlesticks",
            params={"interval": intervalo, "limit": limite},
        )
        # A API retorna lista de listas: [timestamp, open, high, low, close, volume]
        return dados if isinstance(dados, list) else dados.get("data", [])

    def orderbook(self, par: str = config.PAR, depth: int = 5) -> dict:
        """Retorna livro de ordens."""
        return self._get(f"/markets/{par}/orderbook", params={"limit": depth})

    # ── Endpoints privados ────────────────────────────────────────────────────

    def saldo(self) -> list[dict]:
        """Retorna saldo de todas as moedas da conta."""
        dados = self._get("/accounts", auth=True)
        return dados.get("data", dados) if isinstance(dados, dict) else dados

    def saldo_moeda(self, moeda: str) -> float:
        """Retorna saldo disponível de uma moeda específica (ex: 'BRL', 'BTC')."""
        for item in self.saldo():
            currency = item.get("currency_symbol", item.get("currency", "")).upper()
            if currency == moeda.upper():
                disponivel = item.get("balance_available", item.get("available", 0))
                return float(disponivel)
        return 0.0

    def criar_ordem(
        self,
        lado: str,              # "BUY" ou "SELL"
        tipo: str = "MARKET",
        quantidade_quote: Optional[float] = None,   # BRL (para compra market)
        quantidade_base: Optional[float] = None,    # BTC (para venda market)
        preco: Optional[float] = None,              # apenas para LIMIT
        par: str = config.PAR,
    ) -> dict:
        """
        Cria uma ordem na Foxbit.
        Para compra market: informe quantidade_quote (BRL).
        Para venda market:  informe quantidade_base  (BTC).
        """
        if config.MODO_SIMULACAO:
            log.warning(
                "[SIMULAÇÃO] Ordem %s %s | quote=%s BRL | base=%s BTC | preço=%s",
                lado, tipo, quantidade_quote, quantidade_base, preco,
            )
            return {"simulado": True, "lado": lado, "tipo": tipo}

        corpo: dict = {
            "market_symbol": par,
            "side": lado,
            "type": tipo,
        }
        if quantidade_quote is not None:
            corpo["quote_quantity"] = str(round(quantidade_quote, 2))
        if quantidade_base is not None:
            corpo["quantity"] = str(round(quantidade_base, 8))
        if preco is not None:
            corpo["price"] = str(round(preco, 2))

        return self._post("/orders", corpo)

    def min_notional(self, par: str = config.PAR) -> float:
        """
        Consulta /markets e extrai o valor mínimo de ordem (quote) para o par.
        Retorna o valor mínimo em BRL. Fallback: 10.0.
        """
        try:
            dados = self._get("/markets")
            mercados = dados.get("data", dados) if isinstance(dados, dict) else dados
            for m in mercados:
                simbolo = m.get("symbol", m.get("market_symbol", "")).upper()
                if simbolo == par.upper():
                    minimo = m.get("min_quote_amount", m.get("min_order_size", None))
                    if minimo is not None:
                        return float(minimo)
        except Exception as exc:
            log.warning("Não foi possível buscar min_notional da Foxbit: %s", exc)
        return 10.0

    def extrair_valores_ordem(self, resultado: dict, lado: str) -> dict:
        """Extrai BTC e BRL reais executados do retorno da Foxbit."""
        if resultado.get("simulado"):
            return {"btc": 0.0, "brl": 0.0, "real": False}
        btc = float(resultado.get("executed_quantity") or 0)
        brl = float(resultado.get("executed_quote_quantity") or 0)
        if btc > 0 and brl > 0:
            return {"btc": btc, "brl": brl, "real": True}
        return {"btc": 0.0, "brl": 0.0, "real": False}

    def listar_ordens(self, par: str = config.PAR, status: str = "ACTIVE") -> list[dict]:
        dados = self._get(
            "/orders",
            params={"market_symbol": par, "status": status},
            auth=True,
        )
        return dados.get("data", []) if isinstance(dados, dict) else dados

    def cancelar_ordem(self, order_id: str, par: str = config.PAR) -> dict:
        if config.MODO_SIMULACAO:
            return {"simulado": True, "status": "CANCELED"}
        # Foxbit: DELETE /orders/{id} — endpoint varia; implementação placeholder
        log.warning("cancelar_ordem na Foxbit não totalmente implementado — usar com cautela")
        try:
            return self._get(f"/orders/cancel/{order_id}", auth=True)
        except Exception as exc:
            log.error("Falha ao cancelar ordem Foxbit %s: %s", order_id, exc)
            return {"status": "ERROR", "erro": str(exc)}

    def consultar_ordem(self, order_id: str, par: str = config.PAR) -> dict:
        if config.MODO_SIMULACAO:
            return {"status": "FILLED", "btc_executado": 0.0, "brl_executado": 0.0, "preco_medio": 0.0}
        try:
            raw = self._get(f"/orders/{order_id}", auth=True)
            data = raw.get("data", raw) if isinstance(raw, dict) else raw
            btc = float(data.get("executed_quantity", 0))
            brl = float(data.get("executed_quote_quantity", 0))
            status_map = {"FILLED": "FILLED", "ACTIVE": "NEW",
                          "PARTIALLY_FILLED": "PARTIALLY_FILLED",
                          "CANCELED": "CANCELED", "CANCELLED": "CANCELED"}
            return {
                "status":        status_map.get(data.get("status", "").upper(), "UNKNOWN"),
                "btc_executado": btc,
                "brl_executado": brl,
                "preco_medio":   brl / btc if btc > 0 else 0.0,
                "raw":           data,
            }
        except Exception as exc:
            log.error("Falha ao consultar ordem Foxbit: %s", exc)
            return {"status": "UNKNOWN", "btc_executado": 0, "brl_executado": 0, "preco_medio": 0}
