"""
Otimização da estratégia via random search.

Itera centenas de configurações sobre dados históricos cacheados, avalia
retorno % e profit factor, e retorna o top-N.

Uso:
  python optimize.py --amostras 100 --dias 90
"""

import argparse
import json
import os
import random
import sys
import time
from copy import copy
from typing import Optional

import config
import backtest


CACHE_DIR = "/tmp"


def carregar_candles(dias: int, intervalo: str) -> list:
    path = f"{CACHE_DIR}/btcbrl_{dias}d_{intervalo}.json"
    n_velas = {"1h": dias * 24, "4h": dias * 6, "1d": dias}[intervalo]
    if os.path.exists(path):
        return json.load(open(path))
    print(f"Baixando {n_velas} velas {intervalo}…")
    c = backtest.baixar_periodo("BTCBRL", intervalo, n_velas)
    json.dump(c, open(path, "w"))
    return c


# ─────────────────────────────────────────────────────────────────────────────
# Aplicação de configuração
# ─────────────────────────────────────────────────────────────────────────────

PARAMS_BASE = {
    # Stops & TPs (mais largos — em alta forte preciso segurar)
    "ATR_SL_MULT":             [2.0, 2.5, 3.0, 4.0, 5.0],
    "ATR_TP_MULT":             [4.0, 6.0, 8.0, 12.0, 20.0],
    "ATR_TRAILING_MULT":       [2.0, 3.0, 4.0, 5.0, 6.0],
    "TP1_VENDA_FRACAO":        [0.3, 0.5, 0.7],
    # Modos HODL
    "MODO_HODL":               [True, False],
    "MODO_HODL_ADAPTATIVO":    [True, False],
    "TRAILING_MIN_ATIVACAO_PCT":[1.0, 2.0, 3.0, 5.0, 8.0],
    # Sinais
    "SCORE_COMPRA_MIN":        [3, 4, 5, 6],
    "SCORE_VENDA_MIN":         [4, 5, 6, 7, 8],
    "RSI_SOBREVENDA":          [30, 35, 40, 45],
    "RSI_SOBRECOMPRA":         [60, 65, 70],
    "ADX_MIN_TENDENCIA":       [15, 20, 25],
    # DCA
    "DCA_DIP_THRESHOLD_PCT":   [1.5, 2.0, 3.0],
    "DCA_MAX_COTAS_POR_CICLO": [3, 5, 8, 12],
    # Filtro macro
    "EMA200_MARGEM_PCT":       [0.5, 1.0, 2.0, 5.0],
    "BLOQUEAR_COMPRA_BAIXISTA":[True, False],
}


def amostrar() -> dict:
    return {k: random.choice(v) for k, v in PARAMS_BASE.items()}


def aplicar(params: dict):
    for k, v in params.items():
        setattr(config, k, v)
    # IA sempre off no backtest
    config.USAR_IA = False
    # quota derivada
    config.QUOTA_BRL = round(config.SALDO / config.NUM_QUOTAS, 2)


# ─────────────────────────────────────────────────────────────────────────────
# Avaliação de uma configuração
# ─────────────────────────────────────────────────────────────────────────────

def avaliar_config(params: dict, candles_1h: list, candles_macro: list) -> dict:
    aplicar(params)
    estado = backtest.simular(candles_1h, candles_macro, janela=250)

    preco_final = float(candles_1h[-1][4])
    vendas = [t for t in estado.trades if t.tipo == "SELL"]
    compras = [t for t in estado.trades if t.tipo == "BUY"]
    lucros = [v.lucro for v in vendas]

    pos_aberta_brl = estado.btc_acumulado * preco_final
    pnl_total = estado.lucro_realizado + (pos_aberta_brl - estado.brl_investido)
    retorno_pct = pnl_total / config.SALDO * 100

    if vendas:
        bruto_pos = sum(l for l in lucros if l > 0)
        bruto_neg = abs(sum(l for l in lucros if l < 0))
        pf = bruto_pos / bruto_neg if bruto_neg > 0 else float("inf")
        wr = sum(1 for l in lucros if l > 0) / len(vendas) * 100
    else:
        pf = 0.0
        wr = 0.0

    # Max drawdown sobre equity (realizado + não realizado por vela)
    equity_curve = []
    btc_run = 0
    brl_inv_run = 0
    realizado = 0
    for t in estado.trades:
        if t.tipo == "BUY":
            btc_run += t.btc
            brl_inv_run += t.brl
        else:
            fr = t.btc / (btc_run if btc_run > 0 else 1)
            brl_inv_run = max(0, brl_inv_run * (1 - fr))
            btc_run -= t.btc
            realizado += t.lucro
        equity_curve.append(realizado)

    pico = 0.0
    max_dd = 0.0
    for e in equity_curve:
        pico = max(pico, e)
        max_dd = max(max_dd, pico - e)
    max_dd_pct = (max_dd / config.SALDO) * 100

    return {
        "params":       params,
        "retorno_pct":  retorno_pct,
        "pnl_brl":      pnl_total,
        "n_compras":    len(compras),
        "n_vendas":     len(vendas),
        "win_rate":     wr,
        "profit_factor":pf,
        "max_dd_pct":   max_dd_pct,
        "btc_aberto":   estado.btc_acumulado,
        "brl_invest":   estado.brl_investido,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Scoring composto
# ─────────────────────────────────────────────────────────────────────────────

def score(r: dict) -> float:
    """
    Combina retorno %, profit factor e max drawdown num escalar.
    Penaliza configs sem trades ou com PF muito baixo.
    """
    if r["n_vendas"] < 3:
        return -1e9   # configs sem trade nenhum são inúteis
    # Penalidade por drawdown alto
    dd_penalty = max(0, r["max_dd_pct"] - 5) * 2
    # Bônus por profit factor saudável
    pf_bonus = min(r["profit_factor"], 5.0) * 3
    return r["retorno_pct"] - dd_penalty + pf_bonus


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--amostras", type=int, default=100)
    parser.add_argument("--dias",     type=int, default=90)
    parser.add_argument("--seed",     type=int, default=42)
    parser.add_argument("--saida",    default="resultados_otimizacao.json")
    args = parser.parse_args()

    random.seed(args.seed)

    candles_1h    = carregar_candles(args.dias, "1h")
    candles_macro = carregar_candles(args.dias, "4h")
    preco_final   = float(candles_1h[-1][4])
    preco_inicial = float(candles_1h[0][4])
    bh_pct        = (preco_final - preco_inicial) / preco_inicial * 100

    print(f"\nDados: {len(candles_1h)} velas 1h, {len(candles_macro)} velas 4h")
    print(f"Buy & Hold do período: {bh_pct:+.2f}%")
    print(f"Rodando {args.amostras} configurações…\n")

    resultados = []
    t0 = time.time()
    for i in range(args.amostras):
        p = amostrar()
        try:
            r = avaliar_config(p, candles_1h, candles_macro)
            r["score"] = score(r)
            resultados.append(r)
        except Exception as exc:
            print(f"  [{i+1:3d}] erro: {exc}")
            continue
        if (i + 1) % 10 == 0:
            elapsed = time.time() - t0
            eta = elapsed / (i + 1) * (args.amostras - i - 1)
            print(f"  [{i+1:3d}/{args.amostras}] {elapsed:.0f}s | ETA {eta:.0f}s")

    resultados.sort(key=lambda r: r["score"], reverse=True)

    print(f"\n{'═' * 100}")
    print("  TOP 10 CONFIGURAÇÕES")
    print("═" * 100)
    print(f"  Baseline buy & hold: {bh_pct:+.2f}%   Meta: +15.00% (5%/mês)\n")
    for i, r in enumerate(resultados[:10], 1):
        meta = "✅" if r["retorno_pct"] >= 15 else "  "
        print(f"  {meta} #{i} retorno={r['retorno_pct']:+6.2f}%  PF={r['profit_factor']:.2f}  "
              f"WR={r['win_rate']:.0f}%  DD={r['max_dd_pct']:.1f}%  "
              f"trades={r['n_compras']}/{r['n_vendas']}  score={r['score']:.1f}")

    print(f"\n{'═' * 100}")
    print("  MELHOR CONFIGURAÇÃO")
    print("═" * 100)
    best = resultados[0]
    for k, v in best["params"].items():
        print(f"  {k:30s} = {v}")
    print(f"\n  → retorno: {best['retorno_pct']:+.2f}%  vs buy&hold {bh_pct:+.2f}%")
    print(f"  → PF: {best['profit_factor']:.2f}  WR: {best['win_rate']:.0f}%  DD: {best['max_dd_pct']:.2f}%")

    # Salva
    json.dump(resultados, open(args.saida, "w"), default=str, indent=2)
    print(f"\nResultados salvos em {args.saida}")


if __name__ == "__main__":
    main()
