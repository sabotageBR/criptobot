"""
Consultor de IA local via Ollama (deepseek-r1:32b).

Recebe os indicadores técnicos calculados e retorna uma análise
estruturada com recomendação de ação e confiança (0-10).
"""

import json
import os
import re
import urllib.request
import urllib.error
from dataclasses import dataclass
from typing import Optional

from logger import get_logger

log = get_logger("ai_advisor")

# Configurável via .env. Sugestões:
#   deepseek-r1:7b  → 5 GB RAM, raciocínio explícito, lento (PC com 16 GB+)
#   gemma2:2b       → 1.4 GB RAM, médio rápido           (RPi 4+, PC qualquer)
#   gemma3:1b       → 640 MB RAM, super rápido           (RPi 3, qualquer)
#   gemma3:4b       → 3 GB RAM, boa qualidade            (RPi 5 8GB+, PC)
#   phi3:mini       → 2 GB RAM, rápido                   (alternativa Microsoft)
OLLAMA_URL    = os.getenv("OLLAMA_URL",   "http://localhost:11434/api/generate")
MODELO        = os.getenv("OLLAMA_MODEL", "deepseek-r1:7b")
TIMEOUT_SEG   = int(os.getenv("OLLAMA_TIMEOUT", "300"))
NUM_PREDICT   = int(os.getenv("OLLAMA_NUM_PREDICT", "1024"))  # deepseek-r1 usa muito; Gemma 256 basta


@dataclass
class PareceIA:
    acao:      str        # "COMPRAR", "VENDER", "AGUARDAR"
    confianca: int        # 0-10
    motivo:    str
    disponivel: bool = True   # False se Ollama estiver offline


def _chamar_ollama(prompt: str) -> str:
    payload = json.dumps({
        "model":  MODELO,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": 0.2,
            "num_predict": NUM_PREDICT,
        },
    }).encode()

    req = urllib.request.Request(
        OLLAMA_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEG) as resp:
        resultado = json.loads(resp.read().decode())
        return resultado.get("response", "")


def _extrair_json(texto: str) -> dict:
    """Extrai o primeiro bloco JSON válido da resposta do modelo."""
    # Remove bloco <think>...</think> e markdown code fences (```json ... ```)
    sem_think = re.sub(r"<think>.*?</think>", "", texto, flags=re.DOTALL)
    sem_think = re.sub(r"```[a-z]*\n?", "", sem_think)

    match = re.search(r"\{.*?\}", sem_think, re.DOTALL)
    if match:
        return json.loads(match.group())

    # fallback: tenta no texto original (JSON pode estar dentro do <think>)
    match = re.search(r"\{.*?\}", texto, re.DOTALL)
    if match:
        return json.loads(match.group())

    raise ValueError(f"Nenhum JSON encontrado na resposta: {texto[:300]}")


def consultar(
    preco: float,
    rsi: float,
    preco_vs_bb: str,
    tendencia_ema: str,
    macd_momentum: str,
    score_compra: int,
    score_venda: int,
    preco_medio_compra: Optional[float] = None,
    quotas_disponiveis: int = 0,
    quotas_usadas: int = 0,
    brl_investido: float = 0.0,
    btc_acumulado: float = 0.0,
    lucro_realizado: float = 0.0,
    compras_abertas: Optional[list] = None,
    # Novos: contexto de risco e regime
    atr: Optional[float] = None,
    atr_pct: Optional[float] = None,
    adx: Optional[float] = None,
    regime: Optional[str] = None,
    tendencia_macro: Optional[str] = None,
    compra_bloqueada_macro: bool = False,
    # Limites e proteções
    exposicao_pct: Optional[float] = None,
    drawdown_pct: Optional[float] = None,
    pnl_24h_pct: Optional[float] = None,
    saldo_total: Optional[float] = None,
    # Distâncias dinâmicas (caso haja posição)
    dist_stop_pct: Optional[float] = None,
    dist_tp_pct: Optional[float] = None,
    dist_dca_stop_pct: Optional[float] = None,
    dist_pico_pct: Optional[float] = None,
    trailing_ativo: bool = False,
    tp1_executado: bool = False,
    # Limites configurados (pra IA saber as regras do jogo)
    max_daily_loss_pct: Optional[float] = None,
    max_drawdown_pct: Optional[float] = None,
    max_exposure_pct: Optional[float] = None,
    dca_max_desvio_pm_pct: Optional[float] = None,
    # Alertas ativos (CRITICAL / WARNING)
    kill_switch_acionado: bool = False,
    kill_switch_motivo: Optional[str] = None,
    compras_bloqueadas: bool = False,
    alertas_recentes: Optional[list] = None,
) -> PareceIA:
    """
    Consulta o modelo local e retorna um PareceIA com contexto enriquecido
    de risco, regime e proteções. Em caso de falha (Ollama offline, timeout)
    retorna disponivel=False e a operação continua só com os indicadores.
    """
    if preco_medio_compra and preco_medio_compra > 0:
        var = (preco - preco_medio_compra) / preco_medio_compra * 100
        posicao_str = (
            f"- Preço médio das cotas: R$ {preco_medio_compra:,.2f}\n"
            f"- Variação atual: {var:+.2f}%  |  PnL não realizado nas cotas abertas"
        )
    else:
        posicao_str = "- Sem posição aberta"

    quotas_total = quotas_disponiveis + quotas_usadas
    pct_alocado = (quotas_usadas / quotas_total * 100) if quotas_total > 0 else 0.0

    # Lista compacta de quotas (limita pra não inflar prompt)
    if compras_abertas:
        amostra = compras_abertas[-8:]
        linhas_quotas = "\n".join(
            f"  #{c['id']} | R$ {c['brl_gasto']:.2f} @ R$ {c['preco_unitario']:,.0f} "
            f"| PnL R$ {(preco - c['preco_unitario']) * c['btc_recebido']:+.2f}"
            for c in amostra
        )
        suffix = f"  (+ {len(compras_abertas) - len(amostra)} mais)" if len(compras_abertas) > 8 else ""
        secao_quotas = f"QUOTAS ABERTAS ({len(compras_abertas)}):\n{linhas_quotas}{suffix}"
    else:
        secao_quotas = "QUOTAS ABERTAS: nenhuma"

    # ── Contexto de REGIME e VOLATILIDADE ────────────────────────────────────
    regime_lines = []
    if regime:
        regime_lines.append(f"- Regime: {regime}")
    if tendencia_macro:
        regime_lines.append(f"- Tendência macro (EMA200 4h): {tendencia_macro}")
    if adx is not None:
        regime_lines.append(f"- ADX(14): {adx:.1f}  ({'tendência forte' if adx > 25 else 'lateral' if adx < 20 else 'trend moderado'})")
    if atr is not None and atr_pct is not None:
        regime_lines.append(f"- ATR(14): R$ {atr:,.2f}  ({atr_pct:.2f}% do preço — volatilidade {'alta' if atr_pct > 1 else 'baixa'})")
    if compra_bloqueada_macro:
        regime_lines.append(f"- ⚠️ COMPRA BLOQUEADA: preço abaixo da EMA200 macro")
    regime_str = "\n".join(regime_lines) if regime_lines else "(sem dados de regime)"

    # ── PROTEÇÕES e proximidade de gatilhos ──────────────────────────────────
    risco_lines = []
    if exposicao_pct is not None and max_exposure_pct is not None:
        falta = max_exposure_pct - exposicao_pct
        risco_lines.append(
            f"- Exposição em BTC: {exposicao_pct:.1f}%  (max {max_exposure_pct:.0f}% — "
            f"{'BLOQUEIA novas compras' if falta <= 0 else f'falta {falta:.1f}% pro limite'})"
        )
    if drawdown_pct is not None and max_drawdown_pct is not None:
        risco_lines.append(
            f"- Drawdown desde pico: {drawdown_pct:.2f}%  (kill em {max_drawdown_pct:.0f}%)"
        )
    if pnl_24h_pct is not None and max_daily_loss_pct is not None:
        risco_lines.append(
            f"- PnL 24h: {pnl_24h_pct:+.2f}%  (kill se < -{max_daily_loss_pct:.1f}%)"
        )
    if saldo_total:
        risco_lines.append(f"- Saldo total (BRL + BTC em mercado): R$ {saldo_total:,.2f}")
    risco_str = "\n".join(risco_lines) if risco_lines else "(sem dados de proteção)"

    # ── DISTÂNCIAS de gatilhos (quando há posição) ───────────────────────────
    dist_lines = []
    if dist_stop_pct is not None:
        dist_lines.append(f"- Distância pro stop-loss: {dist_stop_pct:+.2f}%")
    if dist_tp_pct is not None:
        dist_lines.append(f"- Distância pro take-profit: {dist_tp_pct:+.2f}%")
    if dist_dca_stop_pct is not None and dca_max_desvio_pm_pct is not None:
        dist_lines.append(
            f"- DCA cap: preço cair {dca_max_desvio_pm_pct:.0f}% abaixo do PM → para de comprar. "
            f"Atual: {dist_dca_stop_pct:+.2f}%"
        )
    if trailing_ativo:
        dist_lines.append(f"- Trailing stop: ATIVO" + (f" (recuo do pico: {dist_pico_pct:.2f}%)" if dist_pico_pct is not None else ""))
    if tp1_executado:
        dist_lines.append(f"- TP1 já executado — restante segue trailing")
    dist_str = "\n".join(dist_lines) if dist_lines else "(sem posição aberta ou sem distâncias relevantes)"

    # Bloco de ALERTAS ATIVOS — destaca críticas pro topo do prompt
    alertas_lines = []
    if kill_switch_acionado:
        alertas_lines.append(f"🚨 CRITICAL — KILL SWITCH ACIONADO: {kill_switch_motivo or 'motivo desconhecido'}")
        alertas_lines.append("   ⛔ Bot suspenso. IA deve recomendar AGUARDAR ou VENDER (preservar capital).")
    if compras_bloqueadas:
        alertas_lines.append("⚠️ WARNING — COMPRAS BLOQUEADAS (max exposure atingido)")
        alertas_lines.append("   IA NÃO deve recomendar COMPRAR; só VENDER ou AGUARDAR.")
    if compra_bloqueada_macro:
        alertas_lines.append("⚠️ WARNING — Preço abaixo da EMA200 macro com margem (bear market)")
        alertas_lines.append("   COMPRAS são auto-bloqueadas pelo bot. IA confirma com VENDER/AGUARDAR.")
    if alertas_recentes:
        alertas_lines.append("📋 Alertas recentes do log:")
        for msg in alertas_recentes[-5:]:
            alertas_lines.append(f"   • {msg}")

    if alertas_lines:
        bloco_alertas = "═══ ⚠️ ALERTAS ATIVOS ═══\n" + "\n".join(alertas_lines) + "\n\n"
    else:
        bloco_alertas = "═══ ✅ Nenhum alerta ativo — operação normal ═══\n\n"

    prompt = f"""Você é um Quant Trader especializado em Bitcoin/BRL na Binance Spot.
Decida COMPRAR, VENDER ou AGUARDAR baseado nos dados abaixo. Priorize SOBREVIVÊNCIA
do capital. Seja cético — nem todo sinal técnico vira lucro.

{bloco_alertas}═══ MERCADO ═══
- Preço BTC/BRL: R$ {preco:,.2f}
- RSI(14): {rsi:.1f}
- Bollinger Bands: {preco_vs_bb}
- EMA(9/21): {tendencia_ema}
- MACD: {macd_momentum}
- Score técnico do bot — COMPRA: {score_compra}/10  ·  VENDA: {score_venda}/10

═══ REGIME & VOLATILIDADE ═══
{regime_str}

═══ POSIÇÃO ATUAL ═══
{posicao_str}
- BRL alocado em BTC: R$ {brl_investido:.2f}
- BTC acumulado: {btc_acumulado:.8f}
- Lucro realizado (histórico): R$ {lucro_realizado:.2f}

═══ CAPITAL (DCA) ═══
- Quotas livres: {quotas_disponiveis} de {quotas_total}  ({100 - pct_alocado:.0f}% disponível)
- {quotas_usadas} já em posição ({pct_alocado:.0f}% alocado)

═══ PROTEÇÕES & KILL SWITCHES ═══
{risco_str}

═══ DISTÂNCIAS PARA GATILHOS ═══
{dist_str}

{secao_quotas}

═══ REGRAS DO BOT ═══
- DCA escalonado: compra mais cotas quanto maior o dip vs preço médio (mas para se cair > {dca_max_desvio_pm_pct if dca_max_desvio_pm_pct else '?'}% do PM).
- Stop-loss em N×ATR abaixo do PM. Take-profit em M×ATR acima.
- Trailing após +X% do pico — segura mais em tendência forte de alta.
- Kill switch: PnL 24h, drawdown e exposição absoluta.

Responda APENAS com JSON válido (sem markdown, sem texto extra):
{{"acao": "COMPRAR" ou "VENDER" ou "AGUARDAR", "confianca": <0-10>, "motivo": "<curto, mencione algum dado específico do contexto>"}}"""

    try:
        resposta = _chamar_ollama(prompt)
        log.debug("Resposta bruta da IA: %s", resposta[:500])
        dados = _extrair_json(resposta)

        acao = str(dados.get("acao", "AGUARDAR")).upper()
        if acao not in ("COMPRAR", "VENDER", "AGUARDAR"):
            acao = "AGUARDAR"

        confianca = int(dados.get("confianca", 5))
        confianca = max(0, min(10, confianca))

        motivo = str(dados.get("motivo", ""))

        return PareceIA(acao=acao, confianca=confianca, motivo=motivo)

    except urllib.error.URLError as e:
        log.warning("Ollama indisponível (%s) — operando sem IA", e)
        return PareceIA(acao="AGUARDAR", confianca=0, motivo="Ollama offline", disponivel=False)
    except Exception as e:
        log.warning("Erro ao consultar IA: %s — operando sem IA", e)
        return PareceIA(acao="AGUARDAR", confianca=0, motivo=str(e), disponivel=False)
