"""
Interface abstrata comum para exchanges.
Toda exchange deve implementar estes métodos.
"""
from abc import ABC, abstractmethod


class ExchangeClient(ABC):

    @abstractmethod
    def ticker(self, par: str) -> dict:
        """
        Retorna dict normalizado:
          last_price, open, high, low, volume, price_change_pct, ask, bid
        """

    @abstractmethod
    def candles(self, par: str, intervalo: str, limite: int) -> list:
        """
        Retorna lista de velas no formato Foxbit/Binance de 11 campos:
        [open_time, open, high, low, close, close_time, base_vol, ...]
        """

    @abstractmethod
    def saldo(self) -> list[dict]:
        """Retorna lista de dicts com currency_symbol, balance_available."""

    @abstractmethod
    def saldo_moeda(self, moeda: str) -> float:
        """Retorna saldo disponível de uma moeda (ex: 'BRL', 'BTC')."""

    def min_notional(self, par: str) -> float:
        """
        Retorna o valor mínimo em BRL por ordem de mercado para o par.
        Subclasses podem sobrescrever para buscar o valor real da exchange.
        Retorna 10.0 como padrão conservador se não implementado.
        """
        return 10.0

    @abstractmethod
    def criar_ordem(
        self,
        lado: str,
        tipo: str,
        quantidade_quote: float | None,
        quantidade_base: float | None,
        preco: float | None,
        par: str,
    ) -> dict:
        """
        Cria ordem de compra ou venda.
        lado: 'BUY' | 'SELL'
        tipo: 'MARKET' | 'LIMIT'
        """

    def extrair_valores_ordem(self, resultado: dict, lado: str) -> dict:
        """
        Extrai valores reais executados do retorno de criar_ordem.
        Retorna {"btc": float, "brl": float, "real": bool}.
        real=True quando os valores vieram da corretora; False quando são estimativas.
        Subclasses devem sobrescrever para parsear o formato específico da exchange.
        """
        return {"btc": 0.0, "brl": 0.0, "real": False}

    def cancelar_ordem(self, order_id: str, par: str) -> dict:
        """Cancela uma ordem aberta. Retorna o estado final da ordem."""
        raise NotImplementedError

    def consultar_ordem(self, order_id: str, par: str) -> dict:
        """
        Consulta status de uma ordem. Retorna dict normalizado:
          {
            "status": "NEW" | "PARTIALLY_FILLED" | "FILLED" | "CANCELED" | "REJECTED" | "EXPIRED",
            "btc_executado": float,
            "brl_executado": float,
            "preco_medio":   float,   # 0 se não executou
          }
        """
        raise NotImplementedError
