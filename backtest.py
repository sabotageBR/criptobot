"""
Backtest da estratégia em dados históricos da Binance.

Uso:
  python backtest.py                    # últimos 90 dias
  python backtest.py --dias 180         # 180 dias
  python backtest.py --intervalo 1h

Importante:
  • Backtest é estimativa, não garantia. Slippage e taxas reais variam.
  • A IA (Ollama) é DESLIGADA no backtest — variável demais para reproduzir.
  • Use isso para comparar parametrizações ANTES de ir pra produção.
"""

import argparse
import time
from dataclasses import dataclass, field
from typing import Optional

import requests

import config
import risk
from strategy import avaliar


@dataclass
class TradeSim:
    timestamp: str
    tipo: str       # "BUY" | "SELL"
    preco: float
    btc: float
    brl: float
    motivo: str
    lucro: float = 0.0


@dataclass
class Estado:
    quotas_disponiveis: int
    brl_investido: float = 0.0
    btc_acumulado: float = 0.0
    preco_medio: float = 0.0
    lucro_realizado: float = 0.0
    preco_max_pos_entrada: float = 0.0
    tp1_executado: bool = False
    trailing_ativo: bool = False
    trades: list[TradeSim] = field(default_factory=list)


def baixar_klines(par: str, intervalo: str, limite: int = 1000, fim_ms: Optional[int] = None) -> list:
    url = "https://api.binance.com/api/v3/klines"
    params = {"symbol": par.upper(), "interval": intervalo, "limit": limite}
    if fim_ms:
        params["endTime"] = fim_ms
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def baixar_periodo(par: str, intervalo: str, n_velas: int) -> list:
    """Pagina /klines para baixar n_velas (Binance limita a 1000 por request)."""
    todas: list = []
    fim_ms = None
    while len(todas) < n_velas:
        lote = baixar_klines(par, intervalo, limite=1000, fim_ms=fim_ms)
        if not lote:
            break
        todas = lote + todas
        fim_ms = lote[0][0] - 1
        time.sleep(0.3)  # rate limit polite
        if len(lote) < 1000:
            break
    return todas[-n_velas:]


# ─────────────────────────────────────────────────────────────────────────────
# Loop de simulação
# ─────────────────────────────────────────────────────────────────────────────

def simular(candles_1h: list, candles_macro: list, janela: int = 250) -> Estado:
    """
    Caminha vela a vela, sempre passando uma janela de candles para avaliar().
    Não permite lookahead — a vela "atual" do bot é a penúltima da janela
    (strategy.avaliar usa vela fechada).
    """
    # Desliga IA no backtest
    config.USAR_IA = False

    estado = Estado(quotas_disponiveis=config.NUM_QUOTAS)
    taxa_pct = config.TAXA_PCT.get(config.EXCHANGE, 0.10)

    # Indexa candles macro por timestamp para lookup eficiente sem lookahead
    macro_ts = [c[0] for c in candles_macro]

    for i in range(janela, len(candles_1h)):
        janela_1h = candles_1h[i - janela : i + 1]
        ts_atual = candles_1h[i][0]

        # Macro: somente velas que fecharam antes do timestamp atual
        idx_macro = 0
        for j, ts in enumerate(macro_ts):
            if ts <= ts_atual:
                idx_macro = j
            else:
                break
        janela_macro = candles_macro[: idx_macro + 1] if idx_macro > 0 else None

        try:
            sinal = avaliar(
                candles=janela_1h,
                candles_macro=janela_macro,
                preco_medio_compra=estado.preco_medio if estado.btc_acumulado > 0 else None,
                quotas_disponiveis=estado.quotas_disponiveis,
                quotas_usadas=config.NUM_QUOTAS - estado.quotas_disponiveis,
                brl_investido=estado.brl_investido,
                btc_acumulado=estado.btc_acumulado,
                lucro_realizado=estado.lucro_realizado,
                compras_abertas=None,
            )
        except Exception:
            continue

        ts_iso = _ts_iso(sinal.preco and candles_1h[i][0])

        # ── Gestão de saída ───────────────────────────────────────────────────
        if estado.btc_acumulado > 0:
            estado.preco_max_pos_entrada = risk.atualizar_preco_maximo(
                sinal.preco, estado.preco_max_pos_entrada
            )
            saida = risk.avaliar_saida(
                preco_atual=sinal.preco,
                preco_medio=estado.preco_medio,
                atr=sinal.atr,
                preco_max_pos_entrada=estado.preco_max_pos_entrada,
                tp1_executado=estado.tp1_executado,
                trailing_ativo=estado.trailing_ativo,
                regime=sinal.regime,
                tendencia_macro=sinal.tendencia_macro,
                adx=sinal.adx,
                macd_momentum=sinal.macd_momentum,
                tendencia_ema=sinal.tendencia_ema,
            )
            if saida.vender:
                if saida.novo_tp1_executado:
                    estado.tp1_executado = True
                if saida.novo_trailing_ativo:
                    estado.trailing_ativo = True
                _vender(estado, sinal.preco, saida.fracao_vender, saida.motivo, taxa_pct, ts_iso)
                continue

        # ── Decisão técnica ───────────────────────────────────────────────────
        if sinal.acao == "COMPRAR":
            n = risk.cotas_a_comprar(sinal.preco, estado.preco_medio, estado.quotas_disponiveis)
            if n > 0:
                _comprar(estado, sinal.preco, n, taxa_pct, ts_iso)
        elif sinal.acao == "VENDER" and estado.btc_acumulado > 0:
            _vender(estado, sinal.preco, 1.0, "Sinal técnico", taxa_pct, ts_iso)

    return estado


def _ts_iso(ts_ms: int) -> str:
    from datetime import datetime
    return datetime.fromtimestamp(ts_ms / 1000).isoformat(timespec="minutes") if ts_ms else ""


# Slippage simulado realista pra ordens MARKET (Binance spot BTCBRL típico)
SLIPPAGE_PCT = 0.08   # 8 bps — entre o preço de close da vela e o preço real efetivo


def _comprar(estado: Estado, preco: float, n_cotas: int, taxa_pct: float, ts: str):
    # MARKET BUY paga um pouco mais que o close — pessimismo realista
    preco_exec = preco * (1 + SLIPPAGE_PCT / 100)
    brl_total = config.QUOTA_BRL * n_cotas
    btc = (brl_total * (1 - taxa_pct / 100)) / preco_exec
    total_btc = estado.btc_acumulado + btc
    if total_btc > 0:
        custo_anterior = estado.preco_medio * estado.btc_acumulado
        estado.preco_medio = (custo_anterior + brl_total) / total_btc
    estado.btc_acumulado += btc
    estado.brl_investido += brl_total
    estado.quotas_disponiveis -= n_cotas
    if estado.preco_max_pos_entrada <= 0:
        estado.preco_max_pos_entrada = preco_exec
    estado.trades.append(TradeSim(ts, "BUY", preco_exec, btc, brl_total, f"DCA {n_cotas} cota(s)"))


def _vender(estado: Estado, preco: float, fracao: float, motivo: str, taxa_pct: float, ts: str):
    # MARKET SELL recebe um pouco menos que o close — pessimismo realista
    preco_exec = preco * (1 - SLIPPAGE_PCT / 100)
    btc_venda = estado.btc_acumulado * fracao
    brl = btc_venda * preco_exec * (1 - taxa_pct / 100)
    brl_invest_lote = estado.brl_investido * fracao
    lucro = brl - brl_invest_lote

    estado.lucro_realizado += lucro
    estado.btc_acumulado   -= btc_venda
    estado.brl_investido   -= brl_invest_lote

    quotas_liberadas = max(1, round((config.NUM_QUOTAS - estado.quotas_disponiveis) * fracao))
    estado.quotas_disponiveis = min(estado.quotas_disponiveis + quotas_liberadas, config.NUM_QUOTAS)

    if estado.btc_acumulado <= 0.000001:
        estado.btc_acumulado = 0.0
        estado.brl_investido = 0.0
        estado.preco_medio   = 0.0
        estado.preco_max_pos_entrada = 0.0
        estado.tp1_executado = False
        estado.trailing_ativo = False

    estado.trades.append(TradeSim(ts, "SELL", preco_exec, btc_venda, brl, motivo, lucro))


# ─────────────────────────────────────────────────────────────────────────────
# Relatório do backtest
# ─────────────────────────────────────────────────────────────────────────────

def imprimir_relatorio(estado: Estado, preco_final: float):
    vendas = [t for t in estado.trades if t.tipo == "SELL"]
    compras = [t for t in estado.trades if t.tipo == "BUY"]
    lucros = [v.lucro for v in vendas]

    print()
    print("=" * 70)
    print("  BACKTEST — RESULTADOS")
    print("=" * 70)
    print(f"  Compras: {len(compras)} | Vendas: {len(vendas)}")
    if vendas:
        vencedoras = [l for l in lucros if l > 0]
        perdedoras = [l for l in lucros if l < 0]
        bruto_pos = sum(vencedoras)
        bruto_neg = abs(sum(perdedoras))
        pf = bruto_pos / bruto_neg if bruto_neg > 0 else float("inf")
        wr = len(vencedoras) / len(vendas) * 100

        print(f"  Win-rate: {wr:.1f}% | Profit factor: {pf:.2f}")
        print(f"  Lucro realizado: R${estado.lucro_realizado:+.2f}")
        print(f"  Melhor trade: R${max(lucros):+.2f} | Pior: R${min(lucros):+.2f}")

    posicao_aberta_brl = estado.btc_acumulado * preco_final
    pnl_total = estado.lucro_realizado + (posicao_aberta_brl - estado.brl_investido)
    retorno_pct = pnl_total / config.SALDO * 100
    print(f"  Posição aberta no fim: {estado.btc_acumulado:.8f} BTC ≈ R${posicao_aberta_brl:.2f}")
    print(f"  BRL investido em aberto: R${estado.brl_investido:.2f}")
    print(f"  PnL TOTAL (realizado + não-realizado): R${pnl_total:+.2f} ({retorno_pct:+.2f}%)")
    print("=" * 70)


def main():
    parser = argparse.ArgumentParser(description="Backtest do CriptoBot")
    parser.add_argument("--dias", type=int, default=90, help="dias de histórico")
    parser.add_argument("--intervalo", default="1h", help="timeframe primário")
    parser.add_argument("--macro", default="4h", help="timeframe macro")
    args = parser.parse_args()

    par = config.PAR
    horas_por_vela = {"1m": 1/60, "5m": 5/60, "15m": 0.25, "1h": 1, "4h": 4, "1d": 24}
    n_1h    = int(args.dias * 24 / horas_por_vela[args.intervalo])
    n_macro = int(args.dias * 24 / horas_por_vela[args.macro])

    print(f"Baixando {n_1h} velas {args.intervalo} e {n_macro} velas {args.macro} de {par}…")
    candles_1h    = baixar_periodo(par, args.intervalo, n_1h)
    candles_macro = baixar_periodo(par, args.macro,    n_macro)
    print(f"Recebidas: {len(candles_1h)} velas {args.intervalo} | {len(candles_macro)} velas {args.macro}")

    if len(candles_1h) < 250:
        print("Histórico insuficiente para warmup (precisa ≥ 250 velas).")
        return

    estado = simular(candles_1h, candles_macro)
    preco_final = float(candles_1h[-1][4])
    imprimir_relatorio(estado, preco_final)


if __name__ == "__main__":
    main()
