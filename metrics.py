"""
Métricas de performance do bot.

Sem medir você não pode melhorar. Calcula:
  • Win-rate (% de trades vencedores)
  • Profit factor (lucro bruto / perda bruta)
  • Retorno absoluto e %
  • Max drawdown (pior queda do equity acumulado)
  • Trade médio, melhor/pior trade
  • Tempo médio em posição (próxima iteração)
"""

from typing import Optional

import database as db
from logger import get_logger

log = get_logger("metrics")


def calcular(saldo_inicial: Optional[float] = None) -> dict:
    vendas = db.todas_vendas()
    if not vendas:
        return {"sem_dados": True}

    lucros = [v["lucro_brl"] for v in vendas]
    n = len(lucros)
    vencedores = [l for l in lucros if l > 0]
    perdedores = [l for l in lucros if l < 0]

    lucro_total   = sum(lucros)
    lucro_bruto   = sum(vencedores)
    perda_bruta   = abs(sum(perdedores))
    win_rate      = len(vencedores) / n * 100
    profit_factor = (lucro_bruto / perda_bruta) if perda_bruta > 0 else float("inf")

    media_geral    = lucro_total / n
    media_vencedor = (sum(vencedores) / len(vencedores)) if vencedores else 0.0
    media_perdedor = (sum(perdedores) / len(perdedores)) if perdedores else 0.0

    # Expectância: lucro médio esperado por trade
    expectancia = (win_rate / 100) * media_vencedor + (1 - win_rate / 100) * media_perdedor

    # Equity curve & max drawdown
    equity = []
    acumulado = 0.0
    pico = 0.0
    max_dd = 0.0
    max_dd_pct = 0.0
    for l in lucros:
        acumulado += l
        equity.append(acumulado)
        pico = max(pico, acumulado)
        dd = pico - acumulado
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = (dd / pico * 100) if pico > 0 else 0.0

    retorno_pct = (lucro_total / saldo_inicial * 100) if saldo_inicial else None

    return {
        "sem_dados":      False,
        "total_trades":   n,
        "vencedores":     len(vencedores),
        "perdedores":     len(perdedores),
        "win_rate":       win_rate,
        "profit_factor":  profit_factor,
        "lucro_total":    lucro_total,
        "retorno_pct":    retorno_pct,
        "lucro_bruto":    lucro_bruto,
        "perda_bruta":    perda_bruta,
        "media_trade":    media_geral,
        "media_vencedor": media_vencedor,
        "media_perdedor": media_perdedor,
        "expectancia":    expectancia,
        "melhor_trade":   max(lucros),
        "pior_trade":     min(lucros),
        "max_drawdown":   max_dd,
        "max_drawdown_pct": max_dd_pct,
    }


def imprimir_relatorio(saldo_inicial: Optional[float] = None):
    m = calcular(saldo_inicial)
    if m.get("sem_dados"):
        log.info("Sem vendas registradas ainda — relatório indisponível.")
        return

    log.info("=" * 70)
    log.info("  📊 PERFORMANCE HISTÓRICA")
    log.info("  Trades: %d | Vencedores: %d | Perdedores: %d | Win-rate: %.1f%%",
             m["total_trades"], m["vencedores"], m["perdedores"], m["win_rate"])
    log.info("  Profit factor: %.2f%s",
             m["profit_factor"],
             " (sem perdas ainda)" if m["perda_bruta"] == 0 else "")
    log.info("  Lucro total: R$%+.2f%s | Expectância/trade: R$%+.2f",
             m["lucro_total"],
             f" ({m['retorno_pct']:+.2f}%)" if m["retorno_pct"] is not None else "",
             m["expectancia"])
    log.info("  Trade médio: R$%+.2f | Vencedor médio: R$%+.2f | Perdedor médio: R$%+.2f",
             m["media_trade"], m["media_vencedor"], m["media_perdedor"])
    log.info("  Melhor: R$%+.2f | Pior: R$%+.2f | Max drawdown: R$%.2f (%.2f%%)",
             m["melhor_trade"], m["pior_trade"], m["max_drawdown"], m["max_drawdown_pct"])

    # Sanidade do edge:
    if m["profit_factor"] < 1.0:
        log.warning("  ⚠️  Profit factor < 1 — estratégia perdendo dinheiro no agregado.")
    elif m["profit_factor"] < 1.3:
        log.warning("  ⚠️  Profit factor baixo (<1.3) — margem fina, revisar parâmetros.")
    elif m["profit_factor"] >= 2.0:
        log.info("  ✅ Profit factor ≥ 2 — estratégia robusta.")

    log.info("=" * 70)
