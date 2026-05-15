"""
Motor de estratégia técnica multi-indicador com filtros macro.

Pipeline de decisão:
  1. Calcula indicadores na vela FECHADA (penúltima) — evita ruído da vela aberta.
  2. Calcula filtro macro (EMA200 no timeframe maior) — não compra em downtrend.
  3. Calcula regime (ADX): tendência vs lateral — ajusta sensibilidade do scoring.
  4. Calcula ATR — exposto para gestão de stops/trailing em risk.py.
  5. Monta score de compra/venda com motivos.
  6. IA local (Ollama) entra como MODULADORA: ±IA_PESO no score, nunca como
     decisão única. Bot funciona sem ela.
  7. Decide ação final pelo score ajustado.

Saídas (TP/SL/trailing) são responsabilidade de risk.avaliar_saida — esta camada
só fornece os números (ATR, preço) e o sinal direcional.
"""

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd
import pandas_ta as ta

import config
import ai_advisor
from logger import get_logger

log = get_logger("strategy")


@dataclass
class Sinal:
    acao: str               # "COMPRAR", "VENDER", "AGUARDAR"
    score: int              # pontuação final ajustada
    score_compra: int
    score_venda: int
    preco: float            # close da vela FECHADA
    rsi: float
    atr: float              # absoluto (em BRL)
    preco_vs_bb: str        # "ABAIXO", "DENTRO", "ACIMA"
    tendencia_ema: str      # "ALTA", "BAIXA", "LATERAL"
    macd_momentum: str      # "BULLISH", "BEARISH", "NEUTRO"
    regime: str             # "TENDENCIA_ALTA", "TENDENCIA_BAIXA", "LATERAL"
    adx: float
    tendencia_macro: str    # "ALTA", "BAIXA", "INDEFINIDO"
    compra_bloqueada_macro: bool
    motivos: list[str] = field(default_factory=list)
    parecer_ia: Optional[str] = None


# ─────────────────────────────────────────────────────────────────────────────
# Conversão e cálculo de indicadores
# ─────────────────────────────────────────────────────────────────────────────

def candles_para_dataframe(candles: list) -> pd.DataFrame:
    if not candles:
        raise ValueError("Lista de candles vazia")

    linhas = [
        {
            "timestamp":  row[0],
            "open":       row[1],
            "high":       row[2],
            "low":        row[3],
            "close":      row[4],
            "volume":     row[6],
        }
        for row in candles
    ]
    df = pd.DataFrame(linhas)
    df[["open", "high", "low", "close", "volume"]] = df[
        ["open", "high", "low", "close", "volume"]
    ].apply(pd.to_numeric, errors="coerce")
    df["timestamp"] = pd.to_datetime(df["timestamp"].astype("int64"), unit="ms")
    df.set_index("timestamp", inplace=True)
    df.sort_index(inplace=True)
    return df


def _calcular_indicadores(df: pd.DataFrame) -> pd.DataFrame:
    df["rsi"] = ta.rsi(df["close"], length=config.RSI_PERIODO)

    bb = ta.bbands(df["close"], length=config.BB_PERIODO, std=config.BB_DESVIO)
    if bb is not None and not bb.empty:
        cols = list(bb.columns)
        df["bb_upper"] = bb[[c for c in cols if c.startswith("BBU")][0]]
        df["bb_mid"]   = bb[[c for c in cols if c.startswith("BBM")][0]]
        df["bb_lower"] = bb[[c for c in cols if c.startswith("BBL")][0]]

    df["ema_curta"] = ta.ema(df["close"], length=config.EMA_CURTA)
    df["ema_longa"] = ta.ema(df["close"], length=config.EMA_LONGA)
    df["ema200"]    = ta.ema(df["close"], length=config.EMA200_PERIODO)

    macd = ta.macd(df["close"], fast=config.MACD_RAPIDA, slow=config.MACD_LENTA, signal=config.MACD_SINAL)
    if macd is not None and not macd.empty:
        df["macd"]        = macd[f"MACD_{config.MACD_RAPIDA}_{config.MACD_LENTA}_{config.MACD_SINAL}"]
        df["macd_signal"] = macd[f"MACDs_{config.MACD_RAPIDA}_{config.MACD_LENTA}_{config.MACD_SINAL}"]
        df["macd_hist"]   = macd[f"MACDh_{config.MACD_RAPIDA}_{config.MACD_LENTA}_{config.MACD_SINAL}"]

    df["atr"] = ta.atr(df["high"], df["low"], df["close"], length=config.ATR_PERIODO)

    adx_df = ta.adx(df["high"], df["low"], df["close"], length=config.ADX_PERIODO)
    if adx_df is not None and not adx_df.empty:
        df["adx"]   = adx_df[f"ADX_{config.ADX_PERIODO}"]
        df["di_p"]  = adx_df[f"DMP_{config.ADX_PERIODO}"]
        df["di_m"]  = adx_df[f"DMN_{config.ADX_PERIODO}"]

    df["vol_media"] = df["volume"].rolling(20).mean()
    return df


def _valor(linha, coluna, default):
    """Acesso seguro a colunas que podem não existir ou ter NaN."""
    if coluna not in linha:
        return default
    v = linha[coluna]
    if pd.isna(v):
        return default
    return float(v)


# ─────────────────────────────────────────────────────────────────────────────
# Avaliação principal
# ─────────────────────────────────────────────────────────────────────────────

def avaliar(
    candles: list,
    candles_macro: Optional[list] = None,
    preco_medio_compra: Optional[float] = None,
    quotas_disponiveis: int = 0,
    quotas_usadas: int = 0,
    brl_investido: float = 0.0,
    btc_acumulado: float = 0.0,
    lucro_realizado: float = 0.0,
    compras_abertas: Optional[list] = None,
    # Contexto de risco (vindos do bot.py — enriquece o prompt da IA)
    exposicao_pct: Optional[float] = None,
    drawdown_pct: Optional[float] = None,
    pnl_24h_pct: Optional[float] = None,
    saldo_total: Optional[float] = None,
    preco_max_pos_entrada: Optional[float] = None,
    trailing_ativo: bool = False,
    tp1_executado: bool = False,
    # Estados críticos
    kill_switch_acionado: bool = False,
    kill_switch_motivo: Optional[str] = None,
    compras_bloqueadas: bool = False,
    alertas_recentes: Optional[list] = None,
) -> Sinal:
    """
    Análise técnica + filtros macro. Retorna Sinal com ação, score e ATR.

    candles:       lista do timeframe primário (config.CANDLE_INTERVALO).
    candles_macro: lista do timeframe maior (config.INTERVALO_MACRO), opcional.
                   Quando ausente, o filtro EMA200 macro é calculado no primário.
    """
    df = candles_para_dataframe(candles)
    df = _calcular_indicadores(df)

    # USAR VELA FECHADA (penúltima) — a última está formando-se e gera ruído.
    if len(df) < 3:
        raise ValueError("Histórico de candles insuficiente.")
    fechada = df.iloc[-2]
    anterior = df.iloc[-3]

    preco   = _valor(fechada, "close", 0.0)
    rsi     = _valor(fechada, "rsi", 50.0)
    ema_c   = _valor(fechada, "ema_curta", preco)
    ema_l   = _valor(fechada, "ema_longa", preco)
    bb_up   = _valor(fechada, "bb_upper", preco * 1.02)
    bb_lo   = _valor(fechada, "bb_lower", preco * 0.98)
    macd_v  = _valor(fechada, "macd", 0.0)
    macd_s  = _valor(fechada, "macd_signal", 0.0)
    macd_h  = _valor(fechada, "macd_hist", 0.0)
    macd_h_ant = _valor(anterior, "macd_hist", 0.0)
    atr     = _valor(fechada, "atr", preco * 0.01)
    adx     = _valor(fechada, "adx", 0.0)
    di_p    = _valor(fechada, "di_p", 0.0)
    di_m    = _valor(fechada, "di_m", 0.0)
    vol     = _valor(fechada, "volume", 0.0)
    vol_med = _valor(fechada, "vol_media", vol)

    # ── Filtro macro: EMA200 no timeframe maior ───────────────────────────────
    tendencia_macro = "INDEFINIDO"
    ema200_macro = None
    if candles_macro:
        try:
            df_m = candles_para_dataframe(candles_macro)
            df_m["ema200"] = ta.ema(df_m["close"], length=config.EMA200_PERIODO)
            ema200_macro = _valor(df_m.iloc[-2], "ema200", 0.0) or None
        except Exception as exc:
            log.warning("Falha ao calcular EMA200 macro: %s", exc)
    if ema200_macro is None:
        ema200_macro = _valor(fechada, "ema200", 0.0) or None

    if ema200_macro and ema200_macro > 0:
        if preco > ema200_macro:
            tendencia_macro = "ALTA"
        else:
            tendencia_macro = "BAIXA"

    margem = ema200_macro * config.EMA200_MARGEM_PCT / 100 if ema200_macro else 0
    compra_bloqueada_macro = (
        config.BLOQUEAR_COMPRA_BAIXISTA
        and ema200_macro is not None
        and preco < (ema200_macro - margem)
    )

    # ── Classificações auxiliares ─────────────────────────────────────────────
    if preco < bb_lo:
        preco_vs_bb = "ABAIXO"
    elif preco > bb_up:
        preco_vs_bb = "ACIMA"
    else:
        preco_vs_bb = "DENTRO"

    if ema_c > ema_l * 1.002:
        tendencia_ema = "ALTA"
    elif ema_c < ema_l * 0.998:
        tendencia_ema = "BAIXA"
    else:
        tendencia_ema = "LATERAL"

    if macd_v > macd_s and macd_h > 0:
        macd_momentum = "BULLISH"
    elif macd_v < macd_s and macd_h < 0:
        macd_momentum = "BEARISH"
    else:
        macd_momentum = "NEUTRO"

    # Regime via ADX:
    #   ADX < 20: lateral (ranging) — Bollinger e RSI funcionam bem
    #   ADX ≥ 20 com DI+ > DI-: tendência de alta — segue tendência
    #   ADX ≥ 20 com DI- > DI+: tendência de baixa — não entra long contra
    if adx < config.ADX_MIN_TENDENCIA:
        regime = "LATERAL"
    elif di_p > di_m:
        regime = "TENDENCIA_ALTA"
    else:
        regime = "TENDENCIA_BAIXA"

    volume_alto = vol > vol_med * 1.2

    # ── Score de COMPRA ───────────────────────────────────────────────────────
    score_compra = 0
    motivos_compra: list[str] = []

    if rsi < 30:
        score_compra += 3
        motivos_compra.append(f"RSI muito baixo ({rsi:.1f} < 30 → forte sobrevenda)")
    elif rsi < config.RSI_SOBREVENDA:
        score_compra += 1
        motivos_compra.append(f"RSI em sobrevenda ({rsi:.1f} < {config.RSI_SOBREVENDA})")

    if preco_vs_bb == "ABAIXO":
        # em regime lateral toques na banda inferior são reversões clássicas
        peso = 3 if regime == "LATERAL" else 2
        score_compra += peso
        motivos_compra.append(f"Preço abaixo da Banda inferior (peso {peso})")

    if macd_momentum == "BULLISH":
        score_compra += 2
        motivos_compra.append("MACD momentum bullish")
    elif macd_h > macd_h_ant and macd_h_ant < 0:
        score_compra += 1
        motivos_compra.append("MACD histograma em reversão (saindo do negativo)")

    if tendencia_ema == "ALTA":
        score_compra += 2
        motivos_compra.append(f"Tendência de alta (EMA{config.EMA_CURTA} > EMA{config.EMA_LONGA})")
    elif tendencia_ema == "LATERAL":
        score_compra += 1
        motivos_compra.append("Tendência lateral (DCA favorável)")

    if volume_alto and macd_momentum == "BULLISH":
        score_compra += 1
        motivos_compra.append("Volume confirmando momentum bullish")

    # Bônus de tendência macro
    if tendencia_macro == "ALTA":
        score_compra += 1
        motivos_compra.append("Tendência macro favorável (preço > EMA200 4h)")

    # Penalidade de regime baixista forte
    if regime == "TENDENCIA_BAIXA":
        score_compra = max(0, score_compra - 3)
        motivos_compra.append("⚠️ Tendência de baixa forte (ADX) — score reduzido")

    # Bloqueio macro absoluto
    if compra_bloqueada_macro:
        score_compra = 0
        motivos_compra.append(
            f"🚫 Compra bloqueada: preço abaixo da EMA200 macro com margem "
            f"({config.EMA200_MARGEM_PCT:.1f}%)"
        )

    # ── Score de VENDA ────────────────────────────────────────────────────────
    score_venda = 0
    motivos_venda: list[str] = []

    if rsi > 70:
        score_venda += 3
        motivos_venda.append(f"RSI muito alto ({rsi:.1f} > 70 → forte sobrecompra)")
    elif rsi > config.RSI_SOBRECOMPRA:
        score_venda += 1
        motivos_venda.append(f"RSI em sobrecompra ({rsi:.1f} > {config.RSI_SOBRECOMPRA})")

    if preco_vs_bb == "ACIMA":
        peso = 3 if regime == "LATERAL" else 2
        score_venda += peso
        motivos_venda.append(f"Preço acima da Banda superior (peso {peso})")

    if macd_momentum == "BEARISH":
        score_venda += 2
        motivos_venda.append("MACD momentum bearish")
    elif macd_h < macd_h_ant and macd_h_ant > 0:
        score_venda += 1
        motivos_venda.append("MACD histograma em reversão (saindo do positivo)")

    if tendencia_ema == "BAIXA":
        score_venda += 2
        motivos_venda.append(f"Tendência de baixa (EMA{config.EMA_CURTA} < EMA{config.EMA_LONGA})")

    if volume_alto and macd_momentum == "BEARISH":
        score_venda += 1
        motivos_venda.append("Volume confirmando movimento bearish")

    # ── IA como MODULADORA (não decisora) ─────────────────────────────────────
    parecer_ia = None
    if config.USAR_IA:
        # Calcula distâncias dinâmicas pra IA entender contexto de gatilhos
        atr_pct = (atr / preco * 100) if preco else None
        if preco_medio_compra and preco_medio_compra > 0 and config.USAR_STOPS_ATR and atr:
            stop_loss   = preco_medio_compra - config.ATR_SL_MULT * atr
            take_profit = preco_medio_compra + config.ATR_TP_MULT * atr
            dist_stop_pct = (preco - stop_loss) / preco * 100
            dist_tp_pct   = (take_profit - preco) / preco * 100
            dist_dca_stop_pct = (preco_medio_compra - preco) / preco_medio_compra * 100
        else:
            dist_stop_pct = dist_tp_pct = dist_dca_stop_pct = None

        dist_pico_pct = None
        if preco_max_pos_entrada and preco_max_pos_entrada > 0:
            dist_pico_pct = (preco - preco_max_pos_entrada) / preco_max_pos_entrada * 100

        ia = ai_advisor.consultar(
            preco=preco,
            rsi=rsi,
            preco_vs_bb=preco_vs_bb,
            tendencia_ema=tendencia_ema,
            macd_momentum=macd_momentum,
            score_compra=score_compra,
            score_venda=score_venda,
            preco_medio_compra=preco_medio_compra,
            quotas_disponiveis=quotas_disponiveis,
            quotas_usadas=quotas_usadas,
            brl_investido=brl_investido,
            btc_acumulado=btc_acumulado,
            lucro_realizado=lucro_realizado,
            compras_abertas=compras_abertas,
            # Novos: contexto de regime + proteções + distâncias
            atr=atr,
            atr_pct=atr_pct,
            adx=adx,
            regime=regime,
            tendencia_macro=tendencia_macro,
            compra_bloqueada_macro=compra_bloqueada_macro,
            exposicao_pct=exposicao_pct,
            drawdown_pct=drawdown_pct,
            pnl_24h_pct=pnl_24h_pct,
            saldo_total=saldo_total,
            dist_stop_pct=dist_stop_pct,
            dist_tp_pct=dist_tp_pct,
            dist_dca_stop_pct=dist_dca_stop_pct,
            dist_pico_pct=dist_pico_pct,
            trailing_ativo=trailing_ativo,
            tp1_executado=tp1_executado,
            max_daily_loss_pct=config.MAX_DAILY_LOSS_PCT,
            max_drawdown_pct=config.MAX_DRAWDOWN_PCT,
            max_exposure_pct=config.MAX_EXPOSURE_PCT,
            dca_max_desvio_pm_pct=config.DCA_MAX_DESVIO_PM_PCT,
            kill_switch_acionado=kill_switch_acionado,
            kill_switch_motivo=kill_switch_motivo,
            compras_bloqueadas=compras_bloqueadas,
            alertas_recentes=alertas_recentes,
        )
        if ia.disponivel:
            parecer_ia = f"IA→{ia.acao} (conf {ia.confianca}/10): {ia.motivo}"
            log.info("Parecer IA (modulador): %s", parecer_ia)
            # Só pondera se a IA está confiante o bastante
            if ia.confianca >= config.IA_CONFIANCA_MIN:
                if ia.acao == "COMPRAR":
                    score_compra += config.IA_PESO_SCORE
                    motivos_compra.append(f"IA confirma compra (+{config.IA_PESO_SCORE})")
                elif ia.acao == "VENDER":
                    score_venda += config.IA_PESO_SCORE
                    motivos_venda.append(f"IA confirma venda (+{config.IA_PESO_SCORE})")
                elif ia.acao == "AGUARDAR":
                    # IA diz pra esperar → reduz convicção dos dois lados
                    if score_compra >= score_venda:
                        score_compra = max(0, score_compra - 1)
                        motivos_compra.append("IA pede cautela (−1 compra)")
                    else:
                        score_venda = max(0, score_venda - 1)
                        motivos_venda.append("IA pede cautela (−1 venda)")

    # ── Decisão final por score ───────────────────────────────────────────────
    # NÃO força venda aqui — TP/SL/trailing são responsabilidade de risk.avaliar_saida,
    # que opera com a posição real e usa ATR. Aqui só sinaliza direção técnica.
    base = Sinal(
        acao="AGUARDAR",
        score=max(score_compra, score_venda),
        score_compra=score_compra,
        score_venda=score_venda,
        preco=preco,
        rsi=rsi,
        atr=atr,
        preco_vs_bb=preco_vs_bb,
        tendencia_ema=tendencia_ema,
        macd_momentum=macd_momentum,
        regime=regime,
        adx=adx,
        tendencia_macro=tendencia_macro,
        compra_bloqueada_macro=compra_bloqueada_macro,
        motivos=[],
        parecer_ia=parecer_ia,
    )

    if score_venda >= config.SCORE_VENDA_MIN and score_venda >= score_compra:
        base.acao = "VENDER"
        base.motivos = motivos_venda
        return base

    if score_compra >= config.SCORE_COMPRA_MIN and not compra_bloqueada_macro:
        base.acao = "COMPRAR"
        base.motivos = motivos_compra
        return base

    base.motivos = [
        f"Score compra={score_compra} (mín {config.SCORE_COMPRA_MIN}) | "
        f"Score venda={score_venda} (mín {config.SCORE_VENDA_MIN}) | "
        f"Regime={regime} | Macro={tendencia_macro}"
    ]
    return base
