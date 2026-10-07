"""
Configurações centrais do CriptoBot.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# ── Exchange ──────────────────────────────────────────────────────────────────
# Opções: "foxbit" | "binance"
EXCHANGE = os.getenv("EXCHANGE", "binance").lower()
PAR      = "BTCBRL"

# ── Foxbit API ────────────────────────────────────────────────────────────────
API_KEY    = os.getenv("FOXBIT_API_KEY", "")
API_SECRET = os.getenv("FOXBIT_API_SECRET", "")
BASE_URL   = "https://api.foxbit.com.br/rest/v3"
WS_URL     = "wss://api.foxbit.com.br/ws/v3/public"

# ── Binance API ───────────────────────────────────────────────────────────────
BINANCE_API_KEY    = os.getenv("BINANCE_API_KEY", "")
BINANCE_API_SECRET = os.getenv("BINANCE_API_SECRET", "")

# ── Capital e DCA ─────────────────────────────────────────────────────────────
# SALDO é dinâmico — atualizado a cada ciclo a partir da corretora.
# Fórmula: SALDO = BRL_livre_na_exchange + BRL_investido_em_BTC (custo).
# O valor do .env serve apenas como fallback em MODO_SIMULACAO ou primeiro boot.
SALDO               = float(os.getenv("SALDO", os.getenv("SALDO_INICIAL", "100.00")))
# COTAS SÃO GERADAS AUTOMATICAMENTE conforme o saldo na corretora.
# Lógica:
#   QUOTA_BRL = max(min_notional, SALDO / NUM_QUOTAS_ALVO)
#   NUM_QUOTAS = int(SALDO / QUOTA_BRL)
# NUM_QUOTAS_ALVO é uma constante interna (não exigida do usuário).
NUM_QUOTAS_ALVO     = int(os.getenv("NUM_QUOTAS_ALVO", "20"))
NUM_QUOTAS          = NUM_QUOTAS_ALVO   # ajustado em runtime
QUOTA_BRL           = round(SALDO / NUM_QUOTAS, 2)
INTERVALO_SEGUNDOS  = int(os.getenv("INTERVALO_SEGUNDOS", "5"))

# DCA escalonado: compra mais cotas quando preço cai vs preço médio (OTIMIZADO)
DCA_ESCALONADO          = os.getenv("DCA_ESCALONADO", "true").lower() == "true"
DCA_DIP_THRESHOLD_PCT   = float(os.getenv("DCA_DIP_THRESHOLD_PCT", "1.5"))  # +1 cota a cada -1.5%
DCA_MAX_COTAS_POR_CICLO = int(os.getenv("DCA_MAX_COTAS_POR_CICLO", "15"))   # mais agressivo em dips

# ── Gestão de risco — % (fallback quando ATR indisponível) ───────────────────
TAKE_PROFIT_PCT          = float(os.getenv("TAKE_PROFIT_PCT", "5.0"))
STOP_LOSS_PCT            = float(os.getenv("STOP_LOSS_PCT", "4.0"))
MAX_POSICAO_ABERTA_PCT   = float(os.getenv("MAX_POSICAO_ABERTA_PCT", "30.0"))

# ── Gestão de risco — ATR dinâmico (OTIMIZADA via backtest 90d BTCBRL) ───────
# Configuração validada por walk-forward: +23.72%/90d, PF 4.67, WR 79%, DD 3.4%
USAR_STOPS_ATR        = os.getenv("USAR_STOPS_ATR", "true").lower() == "true"
ATR_PERIODO           = int(os.getenv("ATR_PERIODO", "14"))
ATR_SL_MULT           = float(os.getenv("ATR_SL_MULT", "5.0"))   # stop-loss largo (5× ATR)
ATR_TP_MULT           = float(os.getenv("ATR_TP_MULT", "8.0"))   # TP em 8× ATR (R:R 1:1.6)
ATR_TRAILING_MULT     = float(os.getenv("ATR_TRAILING_MULT", "5.0"))  # trailing largo

# Partial take-profit: vende esta fração da posição no TP1; o resto fica em trailing
TP1_VENDA_FRACAO      = float(os.getenv("TP1_VENDA_FRACAO", "0.5"))
ATIVAR_TRAILING_APOS_TP1 = os.getenv("ATIVAR_TRAILING_APOS_TP1", "true").lower() == "true"

# Modo HODL: ignora TP1 parcial; só sai com trailing OU stop-loss.
# Trailing só ativa após preço subir TRAILING_MIN_ATIVACAO_PCT % acima da entrada.
MODO_HODL                  = os.getenv("MODO_HODL", "false").lower() == "true"
TRAILING_MIN_ATIVACAO_PCT  = float(os.getenv("TRAILING_MIN_ATIVACAO_PCT", "5.0"))

# Modo HODL ADAPTATIVO (DEFAULT): liga HODL automaticamente quando ADX > min E
# macro EMA200 está em alta. Em mercado lateral usa modo trader normal.
MODO_HODL_ADAPTATIVO       = os.getenv("MODO_HODL_ADAPTATIVO", "true").lower() == "true"

# ── Vender blocos individualmente quando em lucro ────────────────────────────
# A cada ciclo, varre blocos abertos. Os que ATINGIRAM o lucro mínimo são
# candidatos a venda. Pra NÃO perder grandes altas, vende só os MENOS lucrativos
# primeiro (até VENDER_BLOCOS_POR_CICLO) e mantém os mais lucrativos abertos.
VENDER_BLOCOS_INDIVIDUALMENTE = os.getenv("VENDER_BLOCOS_INDIVIDUALMENTE", "true").lower() == "true"
VENDER_BLOCO_LUCRO_MIN_PCT    = float(os.getenv("VENDER_BLOCO_LUCRO_MIN_PCT", "2.0"))
VENDER_BLOCOS_POR_CICLO       = int(os.getenv("VENDER_BLOCOS_POR_CICLO", "1"))

# Quando o sinal técnico detecta UPSIDE FORTE (ADX alto + MACD bullish + EMA9>EMA21
# + macro alta), o trailing-stop fica MAIS LARGO — o bot segura por mais tempo
# pra não cortar tendência boa precocemente. Multiplica ATR_TRAILING_MULT.
UPSIDE_TRAILING_BONUS      = float(os.getenv("UPSIDE_TRAILING_BONUS", "1.6"))
UPSIDE_ADX_MIN             = float(os.getenv("UPSIDE_ADX_MIN", "25"))

# ── Filtros de tendência macro / regime (OTIMIZADO) ──────────────────────────
EMA200_PERIODO          = int(os.getenv("EMA200_PERIODO", "200"))
INTERVALO_MACRO         = os.getenv("INTERVALO_MACRO", "4h")
# Em mercado de alta forte, filtro macro rigoroso atrapalha. Default: tolerante.
# SEGURANÇA: bloqueio ativo por default. Não compra abaixo de EMA200 macro.
# Em bull market validado isso pode ser desligado, mas DEFAULT é proteger.
BLOQUEAR_COMPRA_BAIXISTA = os.getenv("BLOQUEAR_COMPRA_BAIXISTA", "true").lower() == "true"
EMA200_MARGEM_PCT       = float(os.getenv("EMA200_MARGEM_PCT", "2.0"))   # margem mais apertada

ADX_PERIODO          = int(os.getenv("ADX_PERIODO", "14"))
ADX_MIN_TENDENCIA    = float(os.getenv("ADX_MIN_TENDENCIA", "15"))  # mais sensível

# ── Indicadores técnicos (OTIMIZADO) ──────────────────────────────────────────
RSI_PERIODO      = 14
RSI_SOBREVENDA   = 40      # mais sensível para comprar dips (otimizado)
RSI_SOBRECOMPRA  = 70      # menos sensível para vender (deixa correr)
BB_PERIODO       = 20
BB_DESVIO        = 2.0
EMA_CURTA        = 9
EMA_LONGA        = 21
MACD_RAPIDA      = 12
MACD_LENTA       = 26
MACD_SINAL       = 9
CANDLES_LIMIT    = 250     # ↑ necessário para EMA200
CANDLE_INTERVALO = "1h"    # granularidade primária

# ── Pontuação mínima para operar (OTIMIZADO) ─────────────────────────────────
# Agressivo nas compras (captura dips), passivo nas vendas (deixa correr).
SCORE_COMPRA_MIN = 2   # compra mais — confia em DCA escalonado para preço médio
SCORE_VENDA_MIN  = 8   # alto demais para disparar — saídas via trailing/stop

# ── IA: agora MODULADORA, não decisora ────────────────────────────────────────
# A IA soma/subtrai pontos do score técnico, mas a decisão final é da estratégia.
USAR_IA              = os.getenv("USAR_IA", "true").lower() == "true"
IA_PESO_SCORE        = int(os.getenv("IA_PESO_SCORE", "2"))   # +2 / −2 conforme confiança
IA_CONFIANCA_MIN     = int(os.getenv("IA_CONFIANCA_MIN", "6"))  # só pondera se IA confiar ≥ 6/10

# ── Taxas reais por exchange (uso real, não estimado) ─────────────────────────
# Binance spot padrão: 0.1% (0.075% com BNB / 0.075% maker em LIMIT).
# Foxbit: ~0.5% taker.
TAXA_PCT = {
    "binance": float(os.getenv("TAXA_BINANCE_PCT", "0.10")),
    "foxbit":  float(os.getenv("TAXA_FOXBIT_PCT",  "0.50")),
}

# ── Tipo de ordem ─────────────────────────────────────────────────────────────
# LIMIT: ordem com preço fixo no bid/ask. Pode demorar ou não executar.
#        Cancelada automaticamente após ORDEM_TIMEOUT_SEG e quota é devolvida.
#        Vantagem: economiza spread, paga maker fee.
# MARKET: executa imediato pelo preço de mercado. Paga taker fee.
USAR_ORDEM_LIMIT     = os.getenv("USAR_ORDEM_LIMIT", "false").lower() == "true"
ORDEM_TIMEOUT_SEG    = int(os.getenv("ORDEM_TIMEOUT_SEG", "300"))   # 5 min
# Offset do preço LIMIT vs bid/ask. Positivo = mais agressivo (cruza spread).
#   compra: preço_limit = bid × (1 + LIMIT_OFFSET_PCT/100)
#   venda:  preço_limit = ask × (1 - LIMIT_OFFSET_PCT/100)
LIMIT_OFFSET_PCT     = float(os.getenv("LIMIT_OFFSET_PCT", "0.0"))

# ── Reconciliação no startup ─────────────────────────────────────────────────
# No início de cada execução, compara o estado interno (criptobot.db) com o
# saldo real da exchange. A corretora é a FONTE DE VERDADE — qualquer divergência
# gera um ajuste no DB (venda/compra "de reconciliação") com motivo registrado.
RECONCILIAR_NO_STARTUP   = os.getenv("RECONCILIAR_NO_STARTUP", "true").lower() == "true"
# Tolerância em BTC: diffs abaixo disso são ignorados (poeira/arredondamento)
RECONCILIAR_BTC_TOL      = float(os.getenv("RECONCILIAR_BTC_TOL", "0.00001"))
# Roda reconciliação a cada N ciclos (além do startup) — detecta operações manuais
RECONCILIAR_CADA_N_CICLOS = int(os.getenv("RECONCILIAR_CADA_N_CICLOS", "30"))

# ── Kill switches e limites globais (protegem contra blow-up) ────────────────
# Se PERDA NO DIA passar deste %, bot pausa imediatamente.
MAX_DAILY_LOSS_PCT       = float(os.getenv("MAX_DAILY_LOSS_PCT", "5.0"))
# Se drawdown desde o pico do equity passar deste %, pausa.
MAX_DRAWDOWN_PCT         = float(os.getenv("MAX_DRAWDOWN_PCT", "15.0"))
# % máximo do capital exposto em BTC (cap em alocação total).
MAX_EXPOSURE_PCT         = float(os.getenv("MAX_EXPOSURE_PCT", "70.0"))
# DCA stop: se preço cair MAIS QUE este % abaixo do preço médio, PARA DE COMPRAR.
# Evita martingale runaway. Stop-loss técnico vai cuidar do resto.
DCA_MAX_DESVIO_PM_PCT    = float(os.getenv("DCA_MAX_DESVIO_PM_PCT", "8.0"))
# Slippage máximo aceitável em uma ordem MARKET (alerta no log).
SLIPPAGE_MAX_ALERTA_PCT  = float(os.getenv("SLIPPAGE_MAX_ALERTA_PCT", "1.0"))

# ── Auto-detecção de depósitos da Binance ────────────────────────────────────
# A cada N ciclos o bot consulta /sapi/v1/capital/deposit/hisrec e soma
# depósitos novos em estado.total_deposito. Default: 60 (a cada 5 min com
# ciclo de 5s). 0 = desligado (depósitos só via registrar_deposito.py).
VERIFICAR_DEPOSITOS_CADA_N_CICLOS = int(os.getenv("VERIFICAR_DEPOSITOS_CADA_N_CICLOS", "60"))


# ── WebSocket (tempo real Binance) ───────────────────────────────────────────
# Quando ativo, ticker() preferencialmente usa snapshot do stream <par>@ticker
# (latência ~ms vs ~200ms+ da REST e SEM custar weight). Fallback automático
# para REST se o WS estiver offline ou sem dado fresco.
USAR_WEBSOCKET = os.getenv("USAR_WEBSOCKET", "true").lower() == "true"

# ── Servidor WS interno do bot (consumido pelo dashboard) ────────────────────
# Quando ativo, o bot expõe um servidor WS local que publica ticker, estado,
# sinal técnico e eventos de compra/venda. O dashboard conecta nesse stream
# em vez de bater na Binance REST a cada refresh.
BOT_WS_SERVIDOR = os.getenv("BOT_WS_SERVIDOR", "true").lower() == "true"
BOT_WS_HOST     = os.getenv("BOT_WS_HOST", "127.0.0.1")
BOT_WS_PORT     = int(os.getenv("BOT_WS_PORT", "8765"))

# ── Simulação ─────────────────────────────────────────────────────────────────
MODO_SIMULACAO = os.getenv("MODO_SIMULACAO", "true").lower() == "true"
