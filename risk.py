"""
Gestão de risco — trailing stop, take-profit parcial e dimensionamento DCA.

Dois modos de saída:
  • TRADER (default): TP1 parcial (vende fração no alvo) + trailing após TP1.
  • HODL: ignora TP1; só sai com trailing OU stop-loss. Ativa trailing somente
    após preço subir TRAILING_MIN_ATIVACAO_PCT acima da entrada. Recomendado
    quando há forte tendência de alta + macro favorável.

MODO_HODL_ADAPTATIVO escolhe HODL automaticamente quando o regime + macro
indicam tendência clara, e cai para TRADER em mercado lateral.
"""
from dataclasses import dataclass
from typing import Optional

import config


@dataclass
class DecisaoSaida:
    vender: bool
    fracao_vender: float
    motivo: str
    novo_tp1_executado: bool = False
    novo_trailing_ativo: bool = False


def _usa_modo_hodl(regime: Optional[str], tendencia_macro: Optional[str]) -> bool:
    if config.MODO_HODL:
        return True
    if not config.MODO_HODL_ADAPTATIVO:
        return False
    return regime == "TENDENCIA_ALTA" and tendencia_macro == "ALTA"


def _detectar_upside_forte(adx: Optional[float], macd_momentum: Optional[str],
                            tendencia_ema: Optional[str], tendencia_macro: Optional[str]) -> bool:
    """
    Upside forte = tendência confirmada por múltiplos indicadores.
    Nesses casos, trailing fica mais largo (segura por mais tempo).
    Requer TODAS as condições:
      - ADX > UPSIDE_ADX_MIN (trend forte, não lateral)
      - MACD em momentum bullish
      - EMA9 > EMA21 (tendência curta de alta)
      - Macro em alta (EMA200 4h confirma)
    """
    if adx is None or macd_momentum is None or tendencia_ema is None or tendencia_macro is None:
        return False
    return (
        adx > config.UPSIDE_ADX_MIN
        and macd_momentum == "BULLISH"
        and tendencia_ema == "ALTA"
        and tendencia_macro == "ALTA"
    )


def _trailing_mult(adx: Optional[float], macd_momentum: Optional[str],
                    tendencia_ema: Optional[str], tendencia_macro: Optional[str]) -> float:
    """Multiplicador ATR pro trailing — maior em upside forte."""
    base = config.ATR_TRAILING_MULT
    if _detectar_upside_forte(adx, macd_momentum, tendencia_ema, tendencia_macro):
        return base * config.UPSIDE_TRAILING_BONUS
    return base


def avaliar_saida(
    preco_atual: float,
    preco_medio: float,
    atr: Optional[float],
    preco_max_pos_entrada: float,
    tp1_executado: bool,
    trailing_ativo: bool,
    regime: Optional[str] = None,
    tendencia_macro: Optional[str] = None,
    adx: Optional[float] = None,
    macd_momentum: Optional[str] = None,
    tendencia_ema: Optional[str] = None,
) -> DecisaoSaida:
    if preco_medio <= 0:
        return DecisaoSaida(False, 0.0, "Sem posição aberta")

    hodl = _usa_modo_hodl(regime, tendencia_macro)

    # ── Definições de stop/TP ────────────────────────────────────────────────
    if config.USAR_STOPS_ATR and atr and atr > 0:
        stop_loss   = preco_medio - config.ATR_SL_MULT * atr
        take_profit = preco_medio + config.ATR_TP_MULT * atr
        sl_pct = (stop_loss - preco_medio) / preco_medio * 100
        tp_pct = (take_profit - preco_medio) / preco_medio * 100
    else:
        stop_loss   = preco_medio * (1 - config.STOP_LOSS_PCT / 100)
        take_profit = preco_medio * (1 + config.TAKE_PROFIT_PCT / 100)
        sl_pct = -config.STOP_LOSS_PCT
        tp_pct =  config.TAKE_PROFIT_PCT

    variacao_pct = (preco_atual - preco_medio) / preco_medio * 100

    # ── 1) Stop-loss ─────────────────────────────────────────────────────────
    # Após TP1: stop sobe para breakeven (lock-in do lucro restante).
    if tp1_executado:
        stop_loss = preco_medio
        sl_pct = 0.0
    if preco_atual <= stop_loss:
        return DecisaoSaida(
            vender=True,
            fracao_vender=1.0,
            motivo=(f"🛑 STOP-LOSS ({variacao_pct:+.2f}% ≤ {sl_pct:.2f}%)"
                    if not tp1_executado else
                    f"🟡 BREAKEVEN-STOP ({variacao_pct:+.2f}% ≤ 0%) — após TP1"),
        )

    # ── 2) Modo HODL: ativa trailing após movimento mínimo, ignora TP1 ───────
    if hodl:
        # Ativa trailing apenas quando o pico subiu TRAILING_MIN_ATIVACAO_PCT % acima da entrada
        if not trailing_ativo and preco_max_pos_entrada > 0:
            ativacao = preco_medio * (1 + config.TRAILING_MIN_ATIVACAO_PCT / 100)
            if preco_max_pos_entrada >= ativacao:
                return DecisaoSaida(
                    vender=False, fracao_vender=0.0,
                    motivo=f"HODL: trailing ativado (pico R${preco_max_pos_entrada:,.2f} ≥ R${ativacao:,.2f})",
                    novo_trailing_ativo=True,
                )

        if trailing_ativo and preco_max_pos_entrada > 0:
            mult = _trailing_mult(adx, macd_momentum, tendencia_ema, tendencia_macro)
            upside = mult > config.ATR_TRAILING_MULT  # foi expandido?
            if atr and atr > 0 and config.USAR_STOPS_ATR:
                piso = preco_max_pos_entrada - mult * atr
            else:
                piso = preco_max_pos_entrada * (1 - config.STOP_LOSS_PCT / 100)
            if preco_atual <= piso:
                recuo = (preco_atual - preco_max_pos_entrada) / preco_max_pos_entrada * 100
                tag = "📉 HODL TRAILING-STOP (upside)" if upside else "📉 HODL TRAILING-STOP"
                return DecisaoSaida(
                    vender=True, fracao_vender=1.0,
                    motivo=f"{tag} ({recuo:+.2f}% do pico R${preco_max_pos_entrada:,.2f})",
                )
        return DecisaoSaida(False, 0.0, "HODL: aguardando trailing")

    # ── 3) Modo TRADER ───────────────────────────────────────────────────────
    if trailing_ativo and preco_max_pos_entrada > 0:
        mult = _trailing_mult(adx, macd_momentum, tendencia_ema, tendencia_macro)
        if atr and atr > 0 and config.USAR_STOPS_ATR:
            piso = preco_max_pos_entrada - mult * atr
        else:
            piso = preco_max_pos_entrada * (1 - config.STOP_LOSS_PCT / 100)
        if preco_atual <= piso:
            recuo = (preco_atual - preco_max_pos_entrada) / preco_max_pos_entrada * 100
            return DecisaoSaida(
                vender=True, fracao_vender=1.0,
                motivo=f"📉 TRAILING-STOP ({recuo:+.2f}% do pico R${preco_max_pos_entrada:,.2f})",
            )

    if not tp1_executado and preco_atual >= take_profit:
        return DecisaoSaida(
            vender=True,
            fracao_vender=config.TP1_VENDA_FRACAO,
            motivo=f"✅ TP1 ({variacao_pct:+.2f}% ≥ {tp_pct:.2f}%) — vende {config.TP1_VENDA_FRACAO*100:.0f}% e ativa trailing",
            novo_tp1_executado=True,
            novo_trailing_ativo=config.ATIVAR_TRAILING_APOS_TP1,
        )

    return DecisaoSaida(False, 0.0, "Sem gatilho de saída")


def cotas_a_comprar(
    preco_atual: float,
    preco_medio: float,
    quotas_disponiveis: int,
) -> int:
    """
    Decide quantas cotas comprar no ciclo.

    CRÍTICO: respeita DCA_MAX_DESVIO_PM_PCT — se o preço caiu mais que esse %
    abaixo do preço médio, PARA DE COMPRAR. Evita martingale runaway em queda.
    O stop-loss técnico cuida da saída a partir daí.
    """
    if quotas_disponiveis <= 0:
        return 0
    if not config.DCA_ESCALONADO or preco_medio <= 0:
        return 1

    desconto_pct = (preco_medio - preco_atual) / preco_medio * 100

    # KILL DE MARTINGALE: passou do limite, não compra mais
    if desconto_pct >= config.DCA_MAX_DESVIO_PM_PCT:
        return 0

    if desconto_pct <= 0:
        return 1

    extras = int(desconto_pct // config.DCA_DIP_THRESHOLD_PCT)
    cotas = 1 + extras
    return min(cotas, config.DCA_MAX_COTAS_POR_CICLO, quotas_disponiveis)


# ── Kill switches globais ────────────────────────────────────────────────────

def verificar_kill_switches(
    pnl_24h_pct: float,
    drawdown_pct: float,
    exposicao_pct: float,
) -> Optional[str]:
    """
    Avalia se algum gatilho de proteção foi acionado.
    Retorna mensagem do motivo (= ativar kill switch) ou None se OK.
    """
    if pnl_24h_pct <= -config.MAX_DAILY_LOSS_PCT:
        return (f"🚨 MAX DAILY LOSS: {pnl_24h_pct:.2f}% ≤ "
                f"-{config.MAX_DAILY_LOSS_PCT:.1f}%")
    if drawdown_pct >= config.MAX_DRAWDOWN_PCT:
        return (f"🚨 MAX DRAWDOWN: {drawdown_pct:.2f}% ≥ "
                f"{config.MAX_DRAWDOWN_PCT:.1f}%")
    if exposicao_pct >= config.MAX_EXPOSURE_PCT:
        return (f"⚠️ MAX EXPOSURE atingido: {exposicao_pct:.1f}% ≥ "
                f"{config.MAX_EXPOSURE_PCT:.1f}% — bloqueia novas compras")
    return None


def exposicao_atual_pct(brl_investido: float, brl_total: float) -> float:
    """% do capital alocado em BTC."""
    if brl_total <= 0:
        return 0.0
    return brl_investido / brl_total * 100


def atualizar_preco_maximo(preco_atual: float, preco_max_atual: float) -> float:
    return max(preco_atual, preco_max_atual)
