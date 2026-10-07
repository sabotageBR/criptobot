"""
CriptoBot – Bot de trading BTC/BRL (Foxbit ou Binance)
=======================================================

Estratégia DCA com gestão de risco profissional:
  • Compra escalonada (mais cotas em dips maiores)
  • Stops/TPs dinâmicos baseados em ATR
  • Partial take-profit + trailing stop após TP1
  • Filtro macro (EMA200 4h) — não compra contra tendência primária
  • Filtro de regime (ADX) — adapta scoring a tendência/lateralidade
  • IA local como moduladora (não decisora)
  • Estado persistido em SQLite — reinício seguro

Uso:
  python bot.py
"""

import json
import math
import os
import time
import signal
import sys
from collections import deque
from datetime import datetime, timedelta

import config
import database as db
import risk
import bot_websocket as ws_pub
from foxbit_client import FoxbitClient
from binance_client import BinanceClient
from exchange_client import ExchangeClient
from strategy import avaliar, Sinal
from metrics import imprimir_relatorio
from logger import get_logger

log = get_logger("bot")

# ── Cache do min_notional da exchange ─────────────────────────────────────────
# Lido uma vez na inicialização. Usado em vendas e em fechamento de blocos pra
# evitar criar blocos "poeira" (valor < min_notional, não-vendáveis).
_min_notional_atual: float = 10.0  # fallback conservador


def _min_notional(cliente: ExchangeClient | None = None) -> float:
    """Retorna o min_notional cacheado. Se for chamado com cliente, atualiza."""
    global _min_notional_atual
    if cliente is not None:
        try:
            _min_notional_atual = float(cliente.min_notional(config.PAR))
        except Exception:
            pass
    return _min_notional_atual


# ── Canal de eventos do dashboard ─────────────────────────────────────────────
# Buffer circular dos eventos "inteligentes" do bot — momentos significativos
# (compra, venda, kill switch, reconciliação com ajuste, erros). É o que o
# painel de log do dashboard consome via WS, NÃO o tail bruto do criptobot.log
# — assim a UI fica curada e legível.
#
# Cap de 5000 eventos: suficiente pra dias de auditoria sem fazer o broadcast
# WS ficar pesado (cada evento publica a lista inteira; 5000 × ~150B = ~750KB
# por broadcast, tranquilo em localhost).
_eventos_dashboard: deque = deque(maxlen=5000)

# Arquivo de auditoria PERSISTENTE (JSONL) — cada evento é appendado uma vez,
# nunca rotacionado por aqui. Sobrevive a restart do bot. O dashboard pode
# tailar quando o buffer in-memory for menor que o histórico desejado.
EVENTOS_AUDIT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "criptobot-eventos.jsonl"
)


def _evento_dash(msg: str, nivel: str = "info", categoria: str = "sistema") -> None:
    """Registra um evento legível pro dashboard, persiste em JSONL e publica
    no WS.

    nivel:     info | success | warn | error | critical
    categoria: sistema | trade | analise | alerta | config
    """
    ev = {
        "ts":        datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "nivel":     nivel,
        "categoria": categoria,
        "msg":       msg,
    }
    _eventos_dashboard.append(ev)

    # Persistência em JSONL — append-only, durável pra auditoria
    try:
        with open(EVENTOS_AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass  # falha silenciosa — não derruba o bot por causa de log

    # Broadcast pro dashboard ao vivo (lista inteira do buffer). Convertemos
    # o ts ISO em HH:MM:SS — formato esperado pelo render do painel de log.
    if getattr(config, "BOT_WS_SERVIDOR", False):
        try:
            ws_pub.publicar("eventos", [
                {**e, "ts": e["ts"].split("T")[1][:8] if "T" in e["ts"] else e["ts"]}
                for e in _eventos_dashboard
            ])
        except Exception:
            pass

# ── Estado global do bot ──────────────────────────────────────────────────────

estado = {
    "rodando":               True,
    "quotas_disponiveis":    config.NUM_QUOTAS,
    "brl_investido":         0.0,
    "btc_acumulado":         0.0,
    "preco_medio":           0.0,
    "total_compras":         0,
    "total_vendas":          0,
    "lucro_realizado":       0.0,
    "ciclo":                 0,
    "preco_max_pos_entrada": 0.0,
    "tp1_executado":         False,
    "trailing_ativo":        False,
    # Soma de tudo que o usuário depositou na corretora desde o "marco zero"
    # (1ª execução com DB vazio). Cresce automaticamente via verificação
    # periódica da API de depósitos da Binance (ver _verificar_depositos_novos).
    "total_deposito":        0.0,
    # Maior insertTime (ms) de depósito já reconciliado — usado como cursor
    # incremental na próxima consulta à Binance.
    "ultimo_deposito_ts":    0,
    # Saques: análogos a depósitos.
    "total_saque":           0.0,
    "ultimo_saque_ts":       0,
}


def _carregar_estado_do_banco():
    salvo = db.carregar_estado()
    if salvo is None:
        log.info("Banco vazio — iniciando estado zerado.")
        return

    estado.update(salvo)
    estado["rodando"] = True

    if estado["total_vendas"] == 0:
        estado.update(db.posicao_atual())

    if estado["btc_acumulado"] > 0:
        log.warning(
            "POSIÇÃO RESTAURADA: %.8f BTC | PM: R$%.2f | BRL: R$%.2f | Quotas: %d "
            "| TP1=%s | Trailing=%s | Max: R$%.2f",
            estado["btc_acumulado"], estado["preco_medio"], estado["brl_investido"],
            estado["quotas_disponiveis"], estado["tp1_executado"],
            estado["trailing_ativo"], estado["preco_max_pos_entrada"],
        )
    else:
        log.info(
            "Estado restaurado — sem posição | Quotas: %d | Lucro: R$%.2f",
            estado["quotas_disponiveis"], estado["lucro_realizado"],
        )


def _persistir():
    db.salvar_estado({k: v for k, v in estado.items() if k != "rodando"})


def _resumo_estado():
    s = estado
    # Resumo de estado a cada ciclo polui o log — só em DEBUG.
    # Quem quiser ver o estado em tempo real usa o dashboard.
    log.debug(
        "═══ ESTADO ═══ Quotas: %d/%d | BRL: R$%.2f | BTC: %.8f | PM: R$%.2f "
        "| Lucro: R$%.2f | C/V: %d/%d | TP1=%s | Trail=%s",
        s["quotas_disponiveis"], config.NUM_QUOTAS,
        s["brl_investido"], s["btc_acumulado"], s["preco_medio"],
        s["lucro_realizado"], s["total_compras"], s["total_vendas"],
        s["tp1_executado"], s["trailing_ativo"],
    )


def _atualizar_preco_medio(brl_gasto: float, btc_comprado: float):
    total_btc = estado["btc_acumulado"] + btc_comprado
    if total_btc > 0:
        custo_anterior = estado["preco_medio"] * estado["btc_acumulado"]
        estado["preco_medio"] = (custo_anterior + brl_gasto) / total_btc
    estado["btc_acumulado"] += btc_comprado
    estado["brl_investido"] += brl_gasto


def _resetar_gestao_saida():
    """Reseta trailing/TP1 quando a posição é zerada."""
    estado["preco_max_pos_entrada"] = 0.0
    estado["tp1_executado"]         = False
    estado["trailing_ativo"]        = False


# ─────────────────────────────────────────────────────────────────────────────
# COMPRA — uma OU várias cotas (DCA escalonado por dip)
# ─────────────────────────────────────────────────────────────────────────────

def _validar_pre_ordem(cliente: ExchangeClient, lado: str, brl_valor: float, btc_valor: float, preco: float) -> bool:
    """
    Validações antes de enviar a ordem — evita ordens que vão falhar.
    Retorna True se está OK pra enviar.
    """
    min_notional = cliente.min_notional(config.PAR)
    valor_brl = brl_valor if lado == "BUY" else btc_valor * preco

    if valor_brl < min_notional:
        log.error("Ordem %s abaixo do min_notional: R$%.2f < R$%.2f", lado, valor_brl, min_notional)
        return False

    if not config.MODO_SIMULACAO:
        if lado == "BUY":
            brl_disp = cliente.saldo_moeda("BRL")
            if brl_disp < brl_valor * 1.01:  # 1% folga pra fees
                log.error("Saldo BRL insuficiente: R$%.2f < R$%.2f (com folga)", brl_disp, brl_valor)
                return False
        else:
            btc_disp = cliente.saldo_moeda("BTC")
            if btc_disp < btc_valor:
                log.error("Saldo BTC insuficiente: %.8f < %.8f", btc_disp, btc_valor)
                return False
    return True


def _executar_compra(cliente: ExchangeClient, sinal: Sinal):
    # Kill switch: exposição máxima (continua valendo)
    if estado.get("compras_bloqueadas", False):
        log.warning("Compras bloqueadas pelo kill switch (max exposure). Aguardando venda.")
        return

    # Bloqueia se já há ordem BUY pendente — evita dupla alocação
    if any(o["lado"] == "BUY" for o in db.listar_ordens_pendentes()):
        log.debug("Já existe ordem BUY pendente — aguardando processamento.")
        return

    # Sem mais cap de cotas — passa um valor grande pra cotas_a_comprar
    # respeitar apenas os outros limites (DCA escalonado, desvio do PM).
    n_cotas = risk.cotas_a_comprar(
        preco_atual=sinal.preco,
        preco_medio=estado["preco_medio"],
        quotas_disponiveis=9999,
    )
    if n_cotas <= 0:
        if estado["preco_medio"] > 0:
            desvio = (estado["preco_medio"] - sinal.preco) / estado["preco_medio"] * 100
            if desvio >= config.DCA_MAX_DESVIO_PM_PCT:
                log.warning(
                    "⛔ DCA bloqueado: preço -%.2f%% abaixo do PM ≥ limite -%.1f%%. "
                    "Aguardando stop-loss técnico cuidar.",
                    desvio, config.DCA_MAX_DESVIO_PM_PCT,
                )
        return

    # Tamanho da compra: usa QUOTA_BRL × n_cotas, mas LIMITA ao BRL livre real
    # (após remoção das cotas, não há mais reserva — usa o que tem).
    brl_total = round(config.QUOTA_BRL * n_cotas, 2)
    if not config.MODO_SIMULACAO:
        try:
            brl_disp = cliente.saldo_moeda("BRL")
        except Exception:
            brl_disp = brl_total
        # Reserva 1% pra taxas; se sobra ≥ min_notional, compra com isso
        brl_max = max(0.0, brl_disp / 1.01)
        if brl_total > brl_max:
            brl_total = round(brl_max, 2)
            log.debug("Tamanho da compra ajustado pra R$%.2f (BRL disponível: R$%.2f)",
                      brl_total, brl_disp)

    if not _validar_pre_ordem(cliente, "BUY", brl_total, 0, sinal.preco):
        return

    taxa_pct_estim = config.TAXA_PCT.get(config.EXCHANGE, 0.10)
    log.info(
        "💚 COMPRANDO %d cota(s) = R$%.2f de BTC @ R$%.2f | Score compra=%d/venda=%d | Regime=%s",
        n_cotas, brl_total, sinal.preco, sinal.score_compra, sinal.score_venda, sinal.regime,
    )
    for motivo in sinal.motivos:
        log.info("   → %s", motivo)

    # ── Caminho LIMIT (assíncrono, com timeout) ──────────────────────────────
    if config.USAR_ORDEM_LIMIT and not config.MODO_SIMULACAO:
        try:
            ticker = cliente.ticker()
            bid = float(ticker.get("bid") or sinal.preco)
        except Exception:
            bid = sinal.preco

        preco_limit = bid * (1 + config.LIMIT_OFFSET_PCT / 100)
        # Trunca ao tick_size
        try:
            tick = cliente.tick_size(config.PAR) if hasattr(cliente, "tick_size") else 1.0
        except Exception:
            tick = 1.0
        preco_limit = round(preco_limit / tick) * tick
        btc_qty = (brl_total / preco_limit)
        STEP = 0.00001
        btc_qty = int(btc_qty / STEP) * STEP

        if btc_qty <= 0:
            log.error("Quantidade BTC calculada zerou após truncar ao stepSize.")
            return

        try:
            resultado = cliente.criar_ordem(
                lado="BUY", tipo="LIMIT",
                quantidade_base=btc_qty, preco=preco_limit,
            )
            order_id = resultado.get("orderId")
            if not order_id:
                log.error("Resposta sem orderId: %s", resultado)
                return

            # Salva no DB pra ciclo seguinte checar (sem reservar cotas — controle de
            # cotas foi removido; o gating real é o BRL disponível).
            db.salvar_ordem_pendente(
                exchange=config.EXCHANGE, par=config.PAR, lado="BUY",
                order_id=order_id, preco=preco_limit,
                quantidade_base=btc_qty, quantidade_quote=brl_total,
                cotas=n_cotas,
            )
            _persistir()
            log.info(
                "   📤 LIMIT BUY #%s aberta: %.8f BTC @ R$%.2f (timeout %ds)",
                order_id, btc_qty, preco_limit, config.ORDEM_TIMEOUT_SEG,
            )
        except Exception as exc:
            log.error("Falha ao abrir LIMIT BUY: %s", exc)
        return

    # ── Caminho MARKET (síncrono — comportamento original) ───────────────────
    try:
        resultado = cliente.criar_ordem(lado="BUY", quantidade_quote=brl_total)
        log.debug("Resposta da ordem: %s", resultado)

        valores = cliente.extrair_valores_ordem(resultado, "BUY")
        if valores["real"]:
            brl_gasto    = valores["brl"]
            btc_recebido = valores["btc"]
            preco_exec   = brl_gasto / btc_recebido if btc_recebido > 0 else sinal.preco
            taxa_pct = (1 - btc_recebido * sinal.preco / brl_gasto) * 100 if brl_gasto > 0 else taxa_pct_estim
            # Slippage check: compra deveria pagar próximo ao preço atual
            slip_pct = (preco_exec - sinal.preco) / sinal.preco * 100
            if abs(slip_pct) >= config.SLIPPAGE_MAX_ALERTA_PCT:
                log.warning(
                    "⚠️ SLIPPAGE COMPRA: executado R$%.2f vs esperado R$%.2f (%+.2f%%)",
                    preco_exec, sinal.preco, slip_pct,
                )
        else:
            taxa_pct     = taxa_pct_estim
            brl_gasto    = brl_total
            btc_recebido = (brl_total * (1 - taxa_pct / 100)) / sinal.preco
            preco_exec   = sinal.preco

        _atualizar_preco_medio(brl_gasto, btc_recebido)
        estado["quotas_disponiveis"] -= n_cotas
        estado["total_compras"]      += 1

        if estado["preco_max_pos_entrada"] <= 0:
            estado["preco_max_pos_entrada"] = preco_exec

        db.registrar_compra(
            exchange=config.EXCHANGE,
            par=config.PAR,
            preco=preco_exec,
            brl_gasto=brl_gasto,
            btc_recebido=btc_recebido,
            taxa_pct=taxa_pct,
        )
        _persistir()

        log.info(
            "   Compra %d cota(s) | BTC: %.8f | Novo PM: R$%.2f | Quotas rest: %d",
            n_cotas, btc_recebido, estado["preco_medio"], estado["quotas_disponiveis"],
        )
        _evento_dash(
            f"COMPRA {n_cotas}× · {btc_recebido:.6f} BTC @ R${preco_exec:,.0f} · "
            f"R${brl_gasto:,.2f} · PM R${estado['preco_medio']:,.0f}",
            nivel="success", categoria="trade",
        )
        ws_pub.publicar("compra", {
            "preco":      preco_exec,
            "brl_gasto":  brl_gasto,
            "btc":        btc_recebido,
            "cotas":      n_cotas,
            "preco_medio": estado["preco_medio"],
            "timestamp":  datetime.now().isoformat(timespec="seconds"),
        })
        _publicar_estado_ws()
    except Exception as exc:
        log.error("Falha na compra: %s", exc)
        _evento_dash(f"Falha na compra: {exc}", nivel="error", categoria="alerta")


# ─────────────────────────────────────────────────────────────────────────────
# VENDA — fração específica (partial TP, trailing, sinal técnico)
# ─────────────────────────────────────────────────────────────────────────────

def _executar_venda(cliente: ExchangeClient, sinal: Sinal, fracao: float, motivo: str):
    """
    Vende fracao ∈ (0,1] da posição em BTC.
    fracao=1.0 vende tudo; 0.5 vende metade etc.
    """
    if estado["btc_acumulado"] <= 0.000001 or fracao <= 0:
        log.warning("Sem BTC para vender ou fração inválida.")
        return

    # Bloqueia se já há ordem SELL pendente
    if any(o["lado"] == "SELL" for o in db.listar_ordens_pendentes()):
        log.debug("Já existe ordem SELL pendente — aguardando processamento.")
        return

    STEP = 0.00001
    min_notional = cliente.min_notional(config.PAR)

    btc_alvo = estado["btc_acumulado"] * fracao

    if not config.MODO_SIMULACAO:
        btc_saldo = cliente.saldo_moeda("BTC")
        btc_saldo = int(btc_saldo / STEP) * STEP
        btc_alvo = min(btc_alvo, btc_saldo)
    else:
        btc_saldo = estado["btc_acumulado"]

    btc_venda = int(btc_alvo / STEP) * STEP
    btc_venda = min(round(btc_venda, 8), btc_saldo)

    if btc_venda <= 0:
        log.warning("BTC calculado para venda é zero após arredondamento.")
        return

    if btc_venda * sinal.preco < min_notional:
        btc_venda = min(btc_saldo, math.ceil(min_notional / sinal.preco / STEP) * STEP)
        log.warning(
            "Fração ficou abaixo do mínimo notional R$%.2f — ajustada para %.8f BTC.",
            min_notional, btc_venda,
        )
        if btc_venda * sinal.preco < min_notional:
            log.warning("Mesmo após ajuste, valor < mínimo notional. Abortando venda.")
            return

    fracao_real = btc_venda / estado["btc_acumulado"] if estado["btc_acumulado"] > 0 else 0
    fracao_real = min(fracao_real, 1.0)

    taxa_pct_estim = config.TAXA_PCT.get(config.EXCHANGE, 0.10)
    log.info("🔴 VENDENDO %.8f BTC (%.0f%% da posição) @ R$%.2f | %s",
             btc_venda, fracao_real * 100, sinal.preco, motivo)

    # ── Caminho LIMIT ────────────────────────────────────────────────────────
    if config.USAR_ORDEM_LIMIT and not config.MODO_SIMULACAO:
        try:
            ticker = cliente.ticker()
            ask = float(ticker.get("ask") or sinal.preco)
        except Exception:
            ask = sinal.preco

        preco_limit = ask * (1 - config.LIMIT_OFFSET_PCT / 100)
        try:
            tick = cliente.tick_size(config.PAR) if hasattr(cliente, "tick_size") else 1.0
        except Exception:
            tick = 1.0
        preco_limit = round(preco_limit / tick) * tick

        try:
            resultado = cliente.criar_ordem(
                lado="SELL", tipo="LIMIT",
                quantidade_base=btc_venda, preco=preco_limit,
            )
            order_id = resultado.get("orderId")
            if not order_id:
                log.error("Resposta sem orderId: %s", resultado)
                return

            db.salvar_ordem_pendente(
                exchange=config.EXCHANGE, par=config.PAR, lado="SELL",
                order_id=order_id, preco=preco_limit,
                quantidade_base=btc_venda,
                quantidade_quote=btc_venda * preco_limit,
                cotas=int(round(fracao_real * (config.NUM_QUOTAS - estado["quotas_disponiveis"]))),
                motivo_venda=motivo,
            )
            _persistir()
            log.info(
                "   📤 LIMIT SELL #%s aberta: %.8f BTC @ R$%.2f (timeout %ds)",
                order_id, btc_venda, preco_limit, config.ORDEM_TIMEOUT_SEG,
            )
        except Exception as exc:
            log.error("Falha ao abrir LIMIT SELL: %s", exc)
        return

    # ── Caminho MARKET (síncrono) ────────────────────────────────────────────
    try:
        resultado = cliente.criar_ordem(lado="SELL", quantidade_base=btc_venda)
        log.debug("Resposta: %s", resultado)

        valores = cliente.extrair_valores_ordem(resultado, "SELL")
        if valores["real"]:
            brl_recebido = valores["brl"]
            btc_vendido  = valores["btc"]
            preco_exec   = brl_recebido / btc_vendido if btc_vendido > 0 else sinal.preco
            taxa_pct = (1 - brl_recebido / (btc_vendido * sinal.preco)) * 100 if btc_vendido > 0 else taxa_pct_estim
            # Slippage check
            slip_pct = (preco_exec - sinal.preco) / sinal.preco * 100
            if abs(slip_pct) >= config.SLIPPAGE_MAX_ALERTA_PCT:
                log.warning(
                    "⚠️ SLIPPAGE VENDA: executado R$%.2f vs esperado R$%.2f (%+.2f%%)",
                    preco_exec, sinal.preco, slip_pct,
                )
        else:
            taxa_pct     = taxa_pct_estim
            btc_vendido  = btc_venda
            brl_recebido = btc_venda * sinal.preco * (1 - taxa_pct / 100)
            preco_exec   = sinal.preco

        # Custo proporcional do lote vendido
        brl_investido_lote = estado["brl_investido"] * fracao_real
        lucro = brl_recebido - brl_investido_lote
        preco_medio_anterior = estado["preco_medio"]

        estado["lucro_realizado"] += lucro
        estado["total_vendas"]    += 1
        estado["btc_acumulado"]   -= btc_vendido
        estado["brl_investido"]   -= brl_investido_lote

        # Libera quotas proporcionais
        quotas_liberadas = max(1, round(
            (config.NUM_QUOTAS - estado["quotas_disponiveis"]) * fracao_real
        ))
        estado["quotas_disponiveis"] = min(
            estado["quotas_disponiveis"] + quotas_liberadas,
            config.NUM_QUOTAS,
        )

        if estado["btc_acumulado"] <= 0.000001:
            estado["btc_acumulado"] = 0.0
            estado["brl_investido"] = 0.0
            estado["preco_medio"]   = 0.0
            _resetar_gestao_saida()

        db.registrar_venda(
            exchange=config.EXCHANGE,
            par=config.PAR,
            preco=preco_exec,
            btc_vendido=btc_vendido,
            brl_recebido=brl_recebido,
            preco_medio_compra=preco_medio_anterior,
            lucro_brl=lucro,
            motivo=motivo,
            taxa_pct=taxa_pct,
            min_notional=min_notional,
        )
        _persistir()

        emoji = "✅" if lucro >= 0 else "⚠️"
        log.info(
            "%s Venda concluída | BRL: R$%.2f | Lucro lote: R$%+.2f "
            "| Lucro acumulado: R$%.2f | Quotas: %d/%d | BTC restante: %.8f",
            emoji, brl_recebido, lucro, estado["lucro_realizado"],
            estado["quotas_disponiveis"], config.NUM_QUOTAS, estado["btc_acumulado"],
        )
        _evento_dash(
            f"VENDA · {btc_vendido:.6f} BTC @ R${preco_exec:,.0f} · "
            f"R${brl_recebido:,.2f} · PnL R${lucro:+,.2f} · {motivo}",
            nivel="success" if lucro >= 0 else "warn",
            categoria="trade",
        )
        ws_pub.publicar("venda", {
            "preco":        preco_exec,
            "brl_recebido": brl_recebido,
            "btc":          btc_vendido,
            "lucro":        lucro,
            "motivo":       motivo,
            "fracao":       fracao_real,
            "timestamp":    datetime.now().isoformat(timespec="seconds"),
        })
        _publicar_estado_ws()
    except Exception as exc:
        log.error("Falha na venda: %s", exc)
        _evento_dash(f"Falha na venda: {exc}", nivel="error", categoria="alerta")


# ─────────────────────────────────────────────────────────────────────────────
# Ciclo principal
# ─────────────────────────────────────────────────────────────────────────────

def _recarregar_estado_do_banco():
    salvo = db.carregar_estado()
    if salvo is None:
        return
    rodando = estado["rodando"]
    ciclo   = estado["ciclo"]
    estado.update(salvo)
    estado["rodando"] = rodando
    estado["ciclo"]   = ciclo
    # Restaura NUM_QUOTAS que cresceu dinamicamente (config é module-level,
    # não é persistido pelo .env; sobrevive aqui pelo estado["num_quotas"]).
    if salvo.get("num_quotas") and salvo["num_quotas"] > config.NUM_QUOTAS:
        config.NUM_QUOTAS = int(salvo["num_quotas"])


# ─────────────────────────────────────────────────────────────────────────────
# Gestão de ordens LIMIT pendentes
# ─────────────────────────────────────────────────────────────────────────────

def _liberar_cotas(cotas: int):
    """Devolve cotas ao saldo disponível (limite teto NUM_QUOTAS)."""
    estado["quotas_disponiveis"] = min(
        estado["quotas_disponiveis"] + cotas,
        config.NUM_QUOTAS,
    )


def _registrar_fill_compra(ordem: dict, info: dict, parcial: bool):
    """Quando uma ordem LIMIT BUY enche (total ou parcial após cancel)."""
    btc_recebido = info["btc_executado"]
    brl_gasto    = info["brl_executado"]
    if btc_recebido <= 0 or brl_gasto <= 0:
        return False
    preco_exec = info["preco_medio"] or ordem["preco"]
    taxa_pct   = config.TAXA_PCT.get(config.EXCHANGE, 0.10)
    _atualizar_preco_medio(brl_gasto, btc_recebido)
    estado["total_compras"] += 1
    if estado["preco_max_pos_entrada"] <= 0:
        estado["preco_max_pos_entrada"] = preco_exec
    db.registrar_compra(
        exchange=config.EXCHANGE, par=config.PAR,
        preco=preco_exec, brl_gasto=brl_gasto,
        btc_recebido=btc_recebido, taxa_pct=taxa_pct,
    )
    log.info(
        "   ✅ COMPRA %s preenchida: %.8f BTC @ R$%.2f = R$%.2f%s",
        "PARCIAL" if parcial else "TOTAL",
        btc_recebido, preco_exec, brl_gasto,
        f" (de {ordem['cotas']} cotas)" if parcial else "",
    )
    return True


def _registrar_fill_venda(ordem: dict, info: dict, parcial: bool):
    """Quando uma ordem LIMIT SELL enche (total ou parcial após cancel)."""
    btc_vendido  = info["btc_executado"]
    brl_recebido = info["brl_executado"]
    if btc_vendido <= 0 or brl_recebido <= 0:
        return False
    preco_exec = info["preco_medio"] or ordem["preco"]
    taxa_pct   = config.TAXA_PCT.get(config.EXCHANGE, 0.10)

    # Proporcional ao que estava em posição
    fracao_real = btc_vendido / estado["btc_acumulado"] if estado["btc_acumulado"] > 0 else 0
    fracao_real = min(fracao_real, 1.0)
    brl_invest_lote = estado["brl_investido"] * fracao_real
    lucro = brl_recebido - brl_invest_lote
    pm_anterior = estado["preco_medio"]

    estado["lucro_realizado"] += lucro
    estado["total_vendas"]    += 1
    estado["btc_acumulado"]   -= btc_vendido
    estado["brl_investido"]   -= brl_invest_lote

    if estado["btc_acumulado"] <= 0.000001:
        estado["btc_acumulado"] = 0.0
        estado["brl_investido"] = 0.0
        estado["preco_medio"]   = 0.0
        _resetar_gestao_saida()

    db.registrar_venda(
        exchange=config.EXCHANGE, par=config.PAR,
        preco=preco_exec, btc_vendido=btc_vendido,
        brl_recebido=brl_recebido, preco_medio_compra=pm_anterior,
        lucro_brl=lucro, motivo=ordem.get("motivo_venda") or "LIMIT fill",
        taxa_pct=taxa_pct,
        min_notional=_min_notional(),
    )
    emoji = "✅" if lucro >= 0 else "⚠️"
    log.info(
        "   %s VENDA %s preenchida: %.8f BTC @ R$%.2f = R$%.2f (PnL R$%+.2f)",
        emoji, "PARCIAL" if parcial else "TOTAL",
        btc_vendido, preco_exec, brl_recebido, lucro,
    )
    return True


def _verificar_ordens_pendentes(cliente: ExchangeClient):
    """
    Roda no INÍCIO de cada ciclo. Para cada ordem LIMIT no DB:
      - Se FILLED → registra fill, remove
      - Se CANCELED/EXPIRED/REJECTED → libera cotas
      - Se NEW/PARTIALLY_FILLED + idade > timeout → cancela e processa parcial
    """
    pendentes = db.listar_ordens_pendentes()
    if not pendentes:
        return

    agora = datetime.now()
    for ordem in pendentes:
        order_id = ordem["order_id"]
        try:
            info = cliente.consultar_ordem(order_id, ordem["par"])
        except Exception as exc:
            log.error("Falha ao consultar ordem %s: %s — pulando", order_id, exc)
            continue

        status = info.get("status", "UNKNOWN")

        # 1) Preenchida totalmente
        if status == "FILLED":
            if ordem["lado"] == "BUY":
                _liberar_cotas(0)  # cotas já foram debitadas no create; aqui nada a fazer
                _registrar_fill_compra(ordem, info, parcial=False)
            else:
                _registrar_fill_venda(ordem, info, parcial=False)
            db.remover_ordem_pendente(order_id)
            _persistir()
            continue

        # 2) Cancelada externamente / rejeitada
        if status in ("CANCELED", "REJECTED", "EXPIRED"):
            log.warning("Ordem %s com status %s — devolvendo %d cota(s).",
                        order_id, status, ordem["cotas"])
            if ordem["lado"] == "BUY":
                # Se executou alguma coisa parcial antes do cancel, registra
                if info.get("btc_executado", 0) > 0:
                    _registrar_fill_compra(ordem, info, parcial=True)
                    # Devolve só as cotas NÃO executadas
                    fr_executado = info["brl_executado"] / ordem["quantidade_quote"]
                    cotas_devolver = max(0, ordem["cotas"] - round(ordem["cotas"] * fr_executado))
                    _liberar_cotas(cotas_devolver)
                else:
                    _liberar_cotas(ordem["cotas"])
            else:
                if info.get("btc_executado", 0) > 0:
                    _registrar_fill_venda(ordem, info, parcial=True)
            db.remover_ordem_pendente(order_id)
            _persistir()
            continue

        # 3) Ainda aberta — verificar timeout
        try:
            criada = datetime.fromisoformat(ordem["criada_em"])
        except Exception:
            criada = agora
        elapsed = (agora - criada).total_seconds()

        if elapsed >= config.ORDEM_TIMEOUT_SEG:
            log.warning(
                "⏰ Cancelando ordem %s — %ds > timeout %ds (status=%s, executado=%.8f BTC)",
                order_id, int(elapsed), config.ORDEM_TIMEOUT_SEG,
                status, info.get("btc_executado", 0),
            )
            try:
                cliente.cancelar_ordem(order_id, ordem["par"])
            except Exception as exc:
                log.error("Falha ao cancelar ordem %s: %s — deixando no DB pra retry", order_id, exc)
                continue

            # Após cancelar, processa fill parcial se houve
            if ordem["lado"] == "BUY":
                if info.get("btc_executado", 0) > 0:
                    _registrar_fill_compra(ordem, info, parcial=True)
                    fr_executado = info["brl_executado"] / ordem["quantidade_quote"]
                    cotas_devolver = max(0, ordem["cotas"] - round(ordem["cotas"] * fr_executado))
                    _liberar_cotas(cotas_devolver)
                else:
                    _liberar_cotas(ordem["cotas"])
            else:
                if info.get("btc_executado", 0) > 0:
                    _registrar_fill_venda(ordem, info, parcial=True)
            db.remover_ordem_pendente(order_id)
            _persistir()
        else:
            # ainda dentro do prazo — só atualiza status no DB
            db.atualizar_status_ordem(order_id, status)
            log.debug("⏳ Ordem %s pendente: status=%s, %ds/%ds",
                      order_id, status, int(elapsed), config.ORDEM_TIMEOUT_SEG)


# ─────────────────────────────────────────────────────────────────────────────
# Reconciliação com a corretora (corretora = fonte de verdade)
# ─────────────────────────────────────────────────────────────────────────────

def _reconciliar_com_corretora(cliente: ExchangeClient):
    """
    Compara o estado interno do bot (DB local) com o saldo real na exchange.
    A corretora é fonte de verdade — qualquer divergência ajusta o estado local
    e registra a operação compensatória no histórico (motivo "Reconciliação …").

    Cenários:
      1) BTC corretora < estado: posição reduzida fora do bot → registra VENDA
         de reconciliação pela diferença, pelo preço atual.
      2) BTC corretora > estado: BTC entrou na conta sem ser via bot → registra
         COMPRA de reconciliação (preço médio absorve o lote ao preço atual).
      3) BRL corretora < esperado: ajusta quotas_disponiveis pra baixo.
      4) BRL corretora > esperado: depósito externo → aumenta quotas_disponiveis.

    Em modo simulação não roda — não há corretora real.
    """
    if config.MODO_SIMULACAO:
        log.debug("Reconciliação pulada (modo simulação).")
        return
    if not config.RECONCILIAR_NO_STARTUP:
        log.debug("Reconciliação desativada via config.")
        return

    try:
        brl_real = cliente.saldo_moeda("BRL")
        btc_real = cliente.saldo_moeda("BTC")
        preco    = float(cliente.ticker().get("last_price") or 0)
    except Exception as exc:
        log.error("Reconciliação abortada — não foi possível consultar a corretora: %s", exc)
        return

    if preco <= 0:
        log.error("Reconciliação abortada — preço inválido.")
        return

    log.debug("─" * 70)
    log.debug("🔄 RECONCILIAÇÃO COM A CORRETORA (corretora = fonte de verdade)")
    log.debug("   Corretora: R$%.2f BRL  ·  %.8f BTC (≈ R$%.2f)",
              brl_real, btc_real, btc_real * preco)
    log.debug("   Estado  : R$%.2f investido  ·  %.8f BTC  ·  PM R$%.2f  ·  %d cotas livres",
              estado["brl_investido"], estado["btc_acumulado"], estado["preco_medio"],
              estado["quotas_disponiveis"])

    ajustes = []

    # ── BTC ──────────────────────────────────────────────────────────────────
    btc_diff = btc_real - estado["btc_acumulado"]
    if abs(btc_diff) > config.RECONCILIAR_BTC_TOL:
        if btc_diff < 0:
            # Corretora tem MENOS — algo foi vendido fora do bot
            btc_fora = abs(btc_diff)
            valor = btc_fora * preco
            if estado["btc_acumulado"] > 0:
                fr = min(1.0, btc_fora / estado["btc_acumulado"])
                brl_invest_lote = estado["brl_investido"] * fr
            else:
                fr = 0.0
                brl_invest_lote = 0.0
            lucro = valor - brl_invest_lote

            db.registrar_venda(
                exchange=config.EXCHANGE, par=config.PAR,
                preco=preco, btc_vendido=btc_fora, brl_recebido=valor,
                preco_medio_compra=estado["preco_medio"],
                lucro_brl=lucro,
                motivo="Reconciliação (BTC ausente na corretora)",
                taxa_pct=0.0,
                min_notional=_min_notional(),
            )
            estado["btc_acumulado"]  -= btc_fora
            estado["brl_investido"]  -= brl_invest_lote
            estado["lucro_realizado"] += lucro
            estado["total_vendas"]   += 1

            if estado["btc_acumulado"] <= 0.000001:
                estado["btc_acumulado"] = 0.0
                estado["brl_investido"] = 0.0
                estado["preco_medio"]   = 0.0
                _resetar_gestao_saida()

            ajustes.append(
                f"VENDA reconciliação: -{btc_fora:.8f} BTC (R${valor:.2f}, PnL R${lucro:+.2f})"
            )
        else:
            # Corretora tem MAIS — alguém depositou/comprou BTC fora do bot
            valor = btc_diff * preco
            db.registrar_compra(
                exchange=config.EXCHANGE, par=config.PAR,
                preco=preco, brl_gasto=valor, btc_recebido=btc_diff,
                taxa_pct=0.0,
            )
            _atualizar_preco_medio(valor, btc_diff)
            estado["total_compras"] += 1
            if estado["preco_max_pos_entrada"] <= 0:
                estado["preco_max_pos_entrada"] = preco
            ajustes.append(
                f"COMPRA reconciliação: +{btc_diff:.8f} BTC (R${valor:.2f}) — preço médio atualizado"
            )
    else:
        log.debug("   ✅ BTC OK (diff %.8f BTC ≤ tolerância %.8f)",
                 btc_diff, config.RECONCILIAR_BTC_TOL)

    # ── BRL: ajusta quotas_disponiveis com o saldo real ──────────────────────
    quotas_reais = min(int(brl_real / config.QUOTA_BRL), config.NUM_QUOTAS)
    if quotas_reais != estado["quotas_disponiveis"]:
        ajustes.append(
            f"Quotas disponíveis: {estado['quotas_disponiveis']} → {quotas_reais} "
            f"(BRL real R${brl_real:.2f} / cota R${config.QUOTA_BRL:.2f})"
        )
        estado["quotas_disponiveis"] = quotas_reais
    else:
        log.debug("   ✅ BRL OK (R$%.2f → %d cotas)", brl_real, quotas_reais)

    if ajustes:
        log.warning("   ⚠️ Ajustes aplicados:")
        for a in ajustes:
            log.warning("      • %s", a)
        log.info("   Estado final: R$%.2f investido · %.8f BTC · PM R$%.2f · %d cotas livres",
                 estado["brl_investido"], estado["btc_acumulado"], estado["preco_medio"],
                 estado["quotas_disponiveis"])
        _evento_dash(
            f"Reconciliação aplicou {len(ajustes)} ajuste(s) — corretora era fonte de verdade",
            nivel="warn", categoria="sistema",
        )
        _persistir()
    else:
        log.debug("   ✅ Estado interno BATE com a corretora — sem ajustes necessários.")
    log.debug("─" * 70)


def _persistir_analise(sinal: Sinal):
    """
    Salva a análise atual no banco (tabela predicoes) — fonte para o dashboard
    e histórico de qualidade dos sinais.
    """
    try:
        db.salvar_predicao({
            "timestamp":        datetime.now().isoformat(timespec="seconds"),
            "acao":             sinal.acao,
            "score_compra":     sinal.score_compra,
            "score_venda":      sinal.score_venda,
            "score_min_compra": config.SCORE_COMPRA_MIN,
            "score_min_venda":  config.SCORE_VENDA_MIN,
            "preco":            sinal.preco,
            "rsi":              sinal.rsi,
            "atr":              sinal.atr,
            "atr_pct":          (sinal.atr / sinal.preco * 100) if sinal.preco else 0,
            "regime":           sinal.regime,
            "adx":              sinal.adx,
            "tendencia_macro":  sinal.tendencia_macro,
            "tendencia_ema":    sinal.tendencia_ema,
            "macd_momentum":    sinal.macd_momentum,
            "preco_vs_bb":      sinal.preco_vs_bb,
            "motivos":          list(sinal.motivos)[:6],
            "parecer_ia":       sinal.parecer_ia,
            "usar_ia":          config.USAR_IA,
        })
        # Purga a cada 100 ciclos pra não inflar o DB
        if estado["ciclo"] % 100 == 0:
            db.purgar_predicoes_antigas(manter=1000)
    except Exception as exc:
        log.debug("Falha ao salvar predição: %s", exc)


def _calcular_indicadores_risco() -> dict:
    """Calcula PnL 24h, drawdown e exposição. Retorna dict pra reusar em log + IA."""
    from datetime import timedelta
    try:
        agora = datetime.now()
        vendas = db.todas_vendas()
        lucro_24h = 0.0
        for v in vendas:
            try:
                ts = datetime.fromisoformat(v["timestamp"])
                if agora - ts <= timedelta(hours=24):
                    lucro_24h += v["lucro_brl"]
            except Exception:
                continue
        pnl_24h_pct = (lucro_24h / config.SALDO * 100) if config.SALDO > 0 else 0

        equity = 0.0; pico = 0.0
        for v in vendas:
            equity += v["lucro_brl"]
            pico = max(pico, equity)
        drawdown_pct = ((pico - equity) / config.SALDO * 100) if config.SALDO > 0 else 0

        exposicao_pct = risk.exposicao_atual_pct(estado["brl_investido"], config.SALDO)
        return {
            "pnl_24h_pct":   pnl_24h_pct,
            "drawdown_pct":  drawdown_pct,
            "exposicao_pct": exposicao_pct,
        }
    except Exception as exc:
        log.error("Erro calculando indicadores de risco: %s", exc)
        return {"pnl_24h_pct": 0, "drawdown_pct": 0, "exposicao_pct": 0}


def _verificar_kill_switches(cliente: ExchangeClient) -> bool:
    """A cada ciclo: avalia gatilhos e retorna True se bot deve PARAR.
    Publica estado em estado['kill_switch_motivo'] e estado['compras_bloqueadas']
    pra que sejam passados pra IA no prompt.
    """
    try:
        ind = _calcular_indicadores_risco()
        motivo = risk.verificar_kill_switches(
            ind["pnl_24h_pct"], ind["drawdown_pct"], ind["exposicao_pct"]
        )
        if motivo:
            log.critical("🚨 KILL SWITCH ACIONADO: %s", motivo)
            log.critical("   PnL 24h: %+.2f%%  |  DD: %.2f%%  |  Exposição: %.1f%%",
                         ind["pnl_24h_pct"], ind["drawdown_pct"], ind["exposicao_pct"])
            _evento_dash(
                f"KILL SWITCH: {motivo} · PnL24h {ind['pnl_24h_pct']:+.2f}% · "
                f"DD {ind['drawdown_pct']:.2f}% · Exp {ind['exposicao_pct']:.1f}%",
                nivel="critical", categoria="alerta",
            )
            estado["kill_switch_motivo"] = motivo
            if "MAX EXPOSURE" in motivo:
                estado["compras_bloqueadas"] = True
                estado["kill_switch_acionado"] = False  # não para tudo, só bloqueia
                return False
            estado["kill_switch_acionado"] = True
            estado["rodando"] = False
            return True
        else:
            estado["compras_bloqueadas"] = False
            estado["kill_switch_acionado"] = False
            estado["kill_switch_motivo"] = None
            return False
    except Exception as exc:
        log.error("Erro em kill switch: %s", exc)
        return False


def _ultimos_alertas_log(n: int = 5) -> list[str]:
    """Lê as últimas N linhas WARNING/CRITICAL/ERROR do criptobot.log."""
    LOG_PATH = "criptobot.log"
    try:
        with open(LOG_PATH, "rb") as f:
            f.seek(0, 2)
            tamanho = f.tell()
            buf = min(tamanho, 16384)
            f.seek(-buf, 2)
            blob = f.read().decode("utf-8", errors="replace")
    except Exception:
        return []
    linhas = blob.splitlines()
    alertas = []
    for ln in reversed(linhas):
        if any(tag in ln for tag in ("[WARNING]", "[ERROR]", "[CRITICAL]")):
            # Tira prefixo "2026-... [LEVEL] [src] " pra ficar curto
            try:
                idx = ln.find("] ", ln.find("] ") + 2) + 2
                msg = ln[idx:] if idx > 2 else ln
            except Exception:
                msg = ln
            alertas.append(msg[:120])
            if len(alertas) >= n:
                break
    return list(reversed(alertas))


def _vender_blocos_em_lucro(cliente: ExchangeClient, sinal: Sinal) -> bool:
    """
    Varre blocos abertos. Se algum tem lucro % >= VENDER_BLOCO_LUCRO_MIN_PCT,
    vende SÓ o BTC daqueles blocos e fecha-os individualmente no DB.

    Retorna True se houve venda (chamador pula resto do ciclo).
    """
    if not config.VENDER_BLOCOS_INDIVIDUALMENTE:
        return False

    blocos = db.blocos_abertos()
    if not blocos:
        return False

    preco = sinal.preco
    limite = config.VENDER_BLOCO_LUCRO_MIN_PCT

    # Identifica blocos que atingiram o lucro mínimo
    em_lucro = []
    for b in blocos:
        if b["preco_compra"] <= 0:
            continue
        pnl_pct = (preco - b["preco_compra"]) / b["preco_compra"] * 100
        if pnl_pct >= limite:
            em_lucro.append((b, pnl_pct))

    if not em_lucro:
        return False

    # Estratégia "não perder grandes altas": vende os blocos com MENOR lucro
    # (já no limite), mantendo os MAIS lucrativos abertos pra capturar continuação.
    em_lucro.sort(key=lambda x: x[1])              # menor lucro primeiro
    candidatos = em_lucro[:config.VENDER_BLOCOS_POR_CICLO]
    deixar = em_lucro[config.VENDER_BLOCOS_POR_CICLO:]

    btc_total = sum(b["btc"] for b, _ in candidatos)
    brl_inv_total = sum(b["brl_gasto"] for b, _ in candidatos)
    pnl_total_esperado = btc_total * preco - brl_inv_total

    log.info(
        "💰 %d/%d bloco(s) ≥ %.1f%% lucro — vendendo %d (menos lucrativos primeiro). PnL est: R$%+.2f",
        len(candidatos), len(em_lucro), limite, len(candidatos), pnl_total_esperado,
    )
    for b, pnl in candidatos:
        log.debug("   ✓ vender bloco#%s  R$%.2f @ R$%.0f  →  %.2f%% lucro",
                  b["id"], b["brl_gasto"], b["preco_compra"], pnl)
    for b, pnl in deixar[:3]:
        log.debug("   · mantém bloco#%s  %.2f%% (deixa correr)",
                  b["id"], pnl)
    if len(deixar) > 3:
        log.debug("   · ... +%d blocos mantidos pra capturar alta", len(deixar) - 3)

    # Renomeia pra reusar o resto da função
    em_lucro = candidatos

    # Validações pré-ordem
    STEP = 0.00001
    min_notional = cliente.min_notional(config.PAR)
    btc_venda = int(btc_total / STEP) * STEP
    if btc_venda * preco < min_notional:
        log.warning("Valor da venda R$%.2f < min_notional R$%.2f. Aguardando mais blocos.",
                    btc_venda * preco, min_notional)
        return False

    if not config.MODO_SIMULACAO:
        btc_saldo = cliente.saldo_moeda("BTC")
        btc_saldo = int(btc_saldo / STEP) * STEP
        btc_venda = min(btc_venda, btc_saldo)
        if btc_venda <= 0:
            log.warning("BTC na corretora insuficiente — pulando venda de blocos.")
            return False

    taxa_pct_estim = config.TAXA_PCT.get(config.EXCHANGE, 0.10)
    try:
        resultado = cliente.criar_ordem(lado="SELL", quantidade_base=btc_venda)
        valores = cliente.extrair_valores_ordem(resultado, "SELL")
        if valores["real"]:
            btc_vendido  = valores["btc"]
            brl_recebido = valores["brl"]
            preco_exec   = brl_recebido / btc_vendido if btc_vendido else preco
            taxa_pct = (1 - brl_recebido / (btc_vendido * preco)) * 100 if btc_vendido > 0 else taxa_pct_estim
        else:
            btc_vendido  = btc_venda
            brl_recebido = btc_venda * preco * (1 - taxa_pct_estim / 100)
            preco_exec   = preco
            taxa_pct     = taxa_pct_estim

        # Calcula PnL e fecha blocos específicos
        lucro = brl_recebido - brl_inv_total
        pm_anterior = estado.get("preco_medio", 0)
        venda_id = db.registrar_venda(
            exchange=config.EXCHANGE, par=config.PAR,
            preco=preco_exec, btc_vendido=btc_vendido,
            brl_recebido=brl_recebido, preco_medio_compra=pm_anterior,
            lucro_brl=lucro, motivo=f"Venda de {len(em_lucro)} bloco(s) em lucro ≥ {limite}%",
            taxa_pct=taxa_pct,
            min_notional=min_notional,
        )
        # registrar_venda já chamou fechar_blocos FIFO. Reverter e fechar os ESPECÍFICOS.
        # Como acabamos de inserir, os blocos fechados pelo FIFO podem não bater com os que queríamos.
        # Estratégia simples: reabrir e fechar pelos IDs corretos.
        try:
            # Reverte fechamentos por FIFO recém-feitos pra essa venda
            with db._conn() as con:
                con.execute("UPDATE blocos SET venda_id=NULL, fechado_em=NULL, "
                            "preco_venda=NULL, pnl_brl=NULL WHERE venda_id=?", (venda_id,))
            db.fechar_blocos_especificos(
                [b["id"] for b, _ in em_lucro], venda_id, preco_exec
            )
        except Exception as exc:
            log.warning("Falha ao reajustar blocos específicos: %s", exc)

        # Estado interno
        estado["btc_acumulado"] -= btc_vendido
        estado["brl_investido"] -= brl_inv_total
        estado["lucro_realizado"] += lucro
        estado["total_vendas"]   += 1
        # Cotas voltam disponíveis
        estado["quotas_disponiveis"] = min(
            estado["quotas_disponiveis"] + len(em_lucro),
            config.NUM_QUOTAS,
        )
        if estado["btc_acumulado"] <= 0.000001:
            estado["btc_acumulado"] = 0.0
            estado["brl_investido"] = 0.0
            estado["preco_medio"]   = 0.0
            _resetar_gestao_saida()

        _persistir()
        emoji = "✅" if lucro >= 0 else "⚠️"
        log.info("%s VENDA POR BLOCOS · %.8f BTC → R$%.2f (PnL realizado R$%+.2f)",
                 emoji, btc_vendido, brl_recebido, lucro)
        _evento_dash(
            f"VENDA {len(em_lucro)} bloco(s) em lucro · {btc_vendido:.6f} BTC · "
            f"R${brl_recebido:,.2f} · PnL R${lucro:+,.2f}",
            nivel="success" if lucro >= 0 else "warn",
            categoria="trade",
        )
        return True
    except Exception as exc:
        log.error("Falha ao vender blocos: %s", exc)
        _evento_dash(f"Falha ao vender blocos: {exc}", nivel="error", categoria="alerta")
        return False


ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def _atualizar_env_var(chave: str, valor: str) -> None:
    """Substitui/adiciona `CHAVE=valor` no arquivo .env. Best-effort.
    Não falha o bot se o arquivo for read-only — só loga warning.
    """
    try:
        try:
            with open(ENV_PATH) as f:
                linhas = f.readlines()
        except FileNotFoundError:
            linhas = []
        marcador = f"{chave}="
        encontrado = False
        for i, ln in enumerate(linhas):
            if ln.lstrip().startswith(marcador):
                linhas[i] = f"{chave}={valor}\n"
                encontrado = True
                break
        if not encontrado:
            linhas.append(f"{chave}={valor}\n")
        with open(ENV_PATH, "w") as f:
            f.writelines(linhas)
    except Exception as exc:
        log.warning("Falha ao persistir %s=%s no .env: %s", chave, valor, exc)


def _publicar_config_ws():
    """Empurra config dinâmico (perfil de lucro) pro dashboard."""
    if not config.BOT_WS_SERVIDOR:
        return
    ws_pub.publicar("config", {
        "VENDER_BLOCO_LUCRO_MIN_PCT": config.VENDER_BLOCO_LUCRO_MIN_PCT,
    })


def _comando_dashboard(cmd: str, payload: dict) -> None:
    """Dispatcher de comandos vindos do dashboard via WS."""
    if cmd == "set_lucro_pct":
        try:
            valor = float(payload.get("value"))
        except (TypeError, ValueError):
            return
        # Sanidade — evita valores absurdos por digitação errada do cliente
        if not (0.1 <= valor <= 50.0):
            log.warning("set_lucro_pct ignorado: valor fora da faixa (%.4f)", valor)
            return
        antigo = config.VENDER_BLOCO_LUCRO_MIN_PCT
        config.VENDER_BLOCO_LUCRO_MIN_PCT = valor
        log.info("📈 LUCRO MIN ajustado %.2f%% → %.2f%% (via dashboard)", antigo, valor)
        _evento_dash(
            f"Lucro mínimo por bloco: {antigo:.1f}% → {valor:.1f}%",
            nivel="info", categoria="config",
        )
        _atualizar_env_var("VENDER_BLOCO_LUCRO_MIN_PCT", f"{valor:g}")
        _publicar_config_ws()
        return
    log.warning("Comando WS desconhecido: %s", cmd)


def _parse_apply_time(v) -> int:
    """Binance retorna `applyTime` em saques como string ("YYYY-MM-DD HH:MM:SS")
    OU em ms. Devolve ms (int). Best-effort — retorna 0 em parse error.
    """
    if v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    try:
        # tenta como ms numérico em string
        return int(float(v))
    except (TypeError, ValueError):
        pass
    try:
        # formato "YYYY-MM-DD HH:MM:SS"
        dt = datetime.strptime(str(v), "%Y-%m-%d %H:%M:%S")
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _verificar_saques_novos(cliente: ExchangeClient) -> int:
    """
    Consulta a Binance por novos saques BRL e soma em `total_saque`.

    Mesma mecânica de `_verificar_depositos_novos`, com 2 diferenças:
      - status filtrado pra 6 (concluído — saque já saiu da conta);
      - `applyTime` vem como string, convertida via `_parse_apply_time`.

    Retorna número de saques NOVOS processados.
    """
    if config.EXCHANGE != "binance":
        return 0
    if not hasattr(cliente, "historico_saques"):
        return 0
    if config.MODO_SIMULACAO:
        return 0

    ultimo_ts = int(estado.get("ultimo_saque_ts", 0) or 0)
    try:
        saques = cliente.historico_saques(
            coin="BRL",
            startTime=ultimo_ts + 1 if ultimo_ts > 0 else None,
            status=6,   # 6 = concluído
            limit=1000,
        )
    except Exception as exc:
        log.warning("Falha ao consultar histórico de saques: %s", exc)
        return 0

    if not saques:
        return 0

    # Normaliza applyTime → ms e ordena
    for s in saques:
        s["_ts_ms"] = _parse_apply_time(s.get("applyTime"))
    saques.sort(key=lambda s: s["_ts_ms"])

    novos = 0
    total_adicionado = 0.0
    novo_ultimo_ts = ultimo_ts
    for s in saques:
        try:
            amount = float(s.get("amount", 0))
            taxa = float(s.get("transactionFee", 0) or 0)
            tx = s.get("txId", "?")
            ts_ms = s["_ts_ms"]
        except (TypeError, ValueError):
            continue
        if amount <= 0 or ts_ms <= ultimo_ts:
            continue
        # Total "saído da conta" = amount + transactionFee
        saida = amount + taxa
        estado["total_saque"] = float(estado.get("total_saque", 0) or 0) + saida
        novo_ultimo_ts = max(novo_ultimo_ts, ts_ms)
        novos += 1
        total_adicionado += saida
        log.info("💸 Saque detectado: -R$%.2f (taxa R$%.2f, txId=%s, ts=%d)",
                 amount, taxa, str(tx)[:16], ts_ms)
        _evento_dash(
            f"Saque detectado · -R${saida:,.2f} (incl. taxa R${taxa:.2f}) · "
            f"total_saque agora R${estado['total_saque']:,.2f}",
            nivel="warn", categoria="sistema",
        )

    if novos > 0:
        estado["ultimo_saque_ts"] = novo_ultimo_ts
        _persistir()
        log.info("💸 %d saque(s) somado(s) · -R$%.2f no total_saque",
                 novos, total_adicionado)
    return novos


def _verificar_depositos_novos(cliente: ExchangeClient) -> int:
    """
    Consulta a Binance por novos depósitos BRL e soma em `total_deposito`.

    Usa `estado['ultimo_deposito_ts']` como cursor incremental — só pega
    depósitos com `insertTime > ultimo_deposito_ts`. Cada um é registrado
    como evento curado no dashboard.

    Retorna número de depósitos NOVOS processados.
    """
    if config.EXCHANGE != "binance":
        return 0   # outras exchanges não implementadas ainda
    if not hasattr(cliente, "historico_depositos"):
        return 0
    if config.MODO_SIMULACAO:
        return 0

    ultimo_ts = int(estado.get("ultimo_deposito_ts", 0) or 0)
    try:
        # +1 pra não re-importar o último já processado
        depositos = cliente.historico_depositos(
            coin="BRL",
            startTime=ultimo_ts + 1 if ultimo_ts > 0 else None,
            status=1,   # só sucesso
            limit=1000,
        )
    except Exception as exc:
        log.warning("Falha ao consultar histórico de depósitos: %s", exc)
        return 0

    if not depositos:
        return 0

    # Ordena por insertTime ascendente pra processar em ordem
    depositos.sort(key=lambda d: int(d.get("insertTime", 0)))

    novos = 0
    total_adicionado = 0.0
    novo_ultimo_ts = ultimo_ts
    for d in depositos:
        try:
            amount = float(d.get("amount", 0))
            inserted = int(d.get("insertTime", 0))
            tx = d.get("txId", "?")
        except (TypeError, ValueError):
            continue
        if amount <= 0 or inserted <= ultimo_ts:
            continue
        estado["total_deposito"] = float(estado.get("total_deposito", 0) or 0) + amount
        novo_ultimo_ts = max(novo_ultimo_ts, inserted)
        novos += 1
        total_adicionado += amount
        log.info("💵 Depósito detectado: +R$%.2f (txId=%s, ts=%d)",
                 amount, str(tx)[:16], inserted)
        _evento_dash(
            f"Depósito detectado · +R${amount:,.2f} · "
            f"total_deposito agora R${estado['total_deposito']:,.2f}",
            nivel="success", categoria="sistema",
        )

    if novos > 0:
        estado["ultimo_deposito_ts"] = novo_ultimo_ts
        _persistir()
        log.info("💵 %d depósito(s) somado(s) · +R$%.2f no total_deposito",
                 novos, total_adicionado)
    return novos


def _publicar_estado_ws():
    """Empurra snapshot do estado interno pro WS (dashboard consome)."""
    if not config.BOT_WS_SERVIDOR:
        return
    payload = {
        "quotas_disponiveis":    estado["quotas_disponiveis"],
        "num_quotas":            config.NUM_QUOTAS,
        "quota_brl":             config.QUOTA_BRL,
        "brl_investido":         estado["brl_investido"],
        "btc_acumulado":         estado["btc_acumulado"],
        "preco_medio":           estado["preco_medio"],
        "total_compras":         estado["total_compras"],
        "total_vendas":          estado["total_vendas"],
        "lucro_realizado":       estado["lucro_realizado"],
        "ciclo":                 estado["ciclo"],
        "preco_max_pos_entrada": estado.get("preco_max_pos_entrada", 0),
        "tp1_executado":         estado.get("tp1_executado", False),
        "trailing_ativo":        estado.get("trailing_ativo", False),
        "saldo_total":           config.SALDO,
        "total_deposito":        estado.get("total_deposito", 0.0),
        "total_saque":           estado.get("total_saque", 0.0),
        "kill_switch_acionado":  estado.get("kill_switch_acionado", False),
        "kill_switch_motivo":    estado.get("kill_switch_motivo"),
        "compras_bloqueadas":    estado.get("compras_bloqueadas", False),
    }
    ws_pub.publicar("estado", payload)


def _publicar_ticker_ws(cliente: ExchangeClient):
    """Empurra ticker corrente pro WS (já vem do WS Binance, custo zero)."""
    if not config.BOT_WS_SERVIDOR:
        return
    try:
        t = cliente.ticker()
        ws_pub.publicar("ticker", t)
    except Exception:
        pass


def _publicar_sinal_ws(sinal: Sinal):
    if not config.BOT_WS_SERVIDOR:
        return
    payload = {
        "acao":            sinal.acao,
        "score_compra":    sinal.score_compra,
        "score_venda":     sinal.score_venda,
        "preco":           sinal.preco,
        "rsi":             sinal.rsi,
        "atr":             sinal.atr,
        "regime":          sinal.regime,
        "adx":             sinal.adx,
        "tendencia_macro": sinal.tendencia_macro,
        "tendencia_ema":   sinal.tendencia_ema,
        "macd_momentum":   sinal.macd_momentum,
        "preco_vs_bb":     sinal.preco_vs_bb,
        "motivos":         list(sinal.motivos)[:6],
        "parecer_ia":      sinal.parecer_ia,
        "timestamp":       datetime.now().isoformat(timespec="seconds"),
    }
    ws_pub.publicar("sinal", payload)


def _ciclo(cliente: ExchangeClient):
    estado["ciclo"] += 1
    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # Cabeçalho do ciclo é puro ruído para o usuário — só em DEBUG.
    log.debug("── Ciclo #%d | %s ──────────────────────", estado["ciclo"], agora)
    ws_pub.publicar("ciclo", {"n": estado["ciclo"], "timestamp": agora})

    _recarregar_estado_do_banco()

    # KILL SWITCH — ANTES de qualquer outra coisa
    if _verificar_kill_switches(cliente):
        log.critical("Bot pausado pelo kill switch. Reinicie manualmente após investigar.")
        return

    # Processar ordens LIMIT pendentes (fill/cancel/timeout)
    try:
        _verificar_ordens_pendentes(cliente)
    except Exception as exc:
        log.error("Erro ao verificar ordens pendentes: %s", exc)

    _sincronizar_saldo_brl(cliente)

    # Reconciliação periódica (a cada N ciclos) — detecta operações manuais
    if config.RECONCILIAR_CADA_N_CICLOS > 0 and \
       estado["ciclo"] % config.RECONCILIAR_CADA_N_CICLOS == 0:
        try:
            _reconciliar_com_corretora(cliente)
        except Exception as exc:
            log.warning("Reconciliação periódica falhou: %s", exc)
        # Aproveita pra limpar blocos dust que possam ter surgido
        try:
            preco_atual = float(cliente.ticker().get("last_price") or 0)
            if preco_atual > 0:
                limpos = db.limpar_blocos_dust(preco_atual, _min_notional())
                if limpos:
                    log.warning("🧹 %d bloco(s) dust limpo(s) em ciclo periódico", len(limpos))
                    _evento_dash(
                        f"{len(limpos)} bloco(s) dust limpo(s) na reconciliação",
                        nivel="info", categoria="sistema",
                    )
        except Exception as exc:
            log.debug("Falha ao limpar dust periódico: %s", exc)

    # Verificação periódica de depósitos E saques na Binance — incremental
    # (startTime = ultimo_*_ts + 1).
    if config.VERIFICAR_DEPOSITOS_CADA_N_CICLOS > 0 and \
       estado["ciclo"] % config.VERIFICAR_DEPOSITOS_CADA_N_CICLOS == 0:
        try:
            _verificar_depositos_novos(cliente)
        except Exception as exc:
            log.debug("Verificação periódica de depósitos falhou: %s", exc)
        try:
            _verificar_saques_novos(cliente)
        except Exception as exc:
            log.debug("Verificação periódica de saques falhou: %s", exc)

    try:
        candles = cliente.candles()
    except Exception as exc:
        log.error("Não foi possível obter candles primários: %s", exc)
        return

    # Candles macro para EMA200 no timeframe maior
    candles_macro = None
    try:
        candles_macro = cliente.candles(intervalo=config.INTERVALO_MACRO, limite=250)
    except Exception as exc:
        log.warning("Não foi possível obter candles macro (%s): %s", config.INTERVALO_MACRO, exc)

    preco_medio = estado["preco_medio"] if estado["btc_acumulado"] > 0 else None
    quotas_usadas = config.NUM_QUOTAS - estado["quotas_disponiveis"]

    # Indicadores de risco pra enriquecer prompt da IA
    ind_risco = _calcular_indicadores_risco()

    try:
        sinal = avaliar(
            candles=candles,
            candles_macro=candles_macro,
            preco_medio_compra=preco_medio,
            quotas_disponiveis=estado["quotas_disponiveis"],
            quotas_usadas=quotas_usadas,
            brl_investido=estado["brl_investido"],
            btc_acumulado=estado["btc_acumulado"],
            lucro_realizado=estado["lucro_realizado"],
            compras_abertas=db.compras_abertas(),
            exposicao_pct=ind_risco["exposicao_pct"],
            drawdown_pct=ind_risco["drawdown_pct"],
            pnl_24h_pct=ind_risco["pnl_24h_pct"],
            saldo_total=config.SALDO,
            preco_max_pos_entrada=estado.get("preco_max_pos_entrada", 0),
            trailing_ativo=estado.get("trailing_ativo", False),
            tp1_executado=estado.get("tp1_executado", False),
            # Estados críticos
            kill_switch_acionado=estado.get("kill_switch_acionado", False),
            kill_switch_motivo=estado.get("kill_switch_motivo"),
            compras_bloqueadas=estado.get("compras_bloqueadas", False),
            alertas_recentes=_ultimos_alertas_log(n=5),
        )
    except Exception as exc:
        log.error("Erro ao avaliar estratégia: %s", exc)
        return

    # Análise a cada ciclo polui — dashboard já mostra tudo isso em painéis
    # próprios (indicators/analytics). Aqui fica só em DEBUG.
    log.debug(
        "Análise: P=R$%.2f | RSI=%.1f | ATR=R$%.2f | BB=%s | Reg=%s (ADX=%.1f) "
        "| Macro=%s | TEMA=%s | MACD=%s | Ação=%s",
        sinal.preco, sinal.rsi, sinal.atr, sinal.preco_vs_bb, sinal.regime,
        sinal.adx, sinal.tendencia_macro, sinal.tendencia_ema, sinal.macd_momentum,
        sinal.acao,
    )
    if sinal.parecer_ia:
        log.debug("   🤖 %s", sinal.parecer_ia)

    # Publica análise pro dashboard (DB) e pro stream WS (tempo real)
    _persistir_analise(sinal)
    _publicar_ticker_ws(cliente)
    _publicar_sinal_ws(sinal)
    _publicar_estado_ws()
    _publicar_config_ws()

    # ── VENDA POR BLOCO EM LUCRO (prioridade máxima) ──────────────────────────
    # Realiza lucro individual quando bloco supera VENDER_BLOCO_LUCRO_MIN_PCT.
    if estado["btc_acumulado"] > 0:
        if _vender_blocos_em_lucro(cliente, sinal):
            _resumo_estado()
            return

    # ── GESTÃO DE SAÍDA (prioridade sobre sinal técnico) ──────────────────────
    # Stop-loss, TP1 parcial e trailing são avaliados ANTES do sinal de venda
    # técnico — eles operam com a posição real e ATR.
    if estado["btc_acumulado"] > 0:
        # Atualiza o máximo (usado pelo trailing)
        estado["preco_max_pos_entrada"] = risk.atualizar_preco_maximo(
            sinal.preco, estado["preco_max_pos_entrada"]
        )

        saida = risk.avaliar_saida(
            preco_atual=sinal.preco,
            preco_medio=estado["preco_medio"],
            atr=sinal.atr,
            preco_max_pos_entrada=estado["preco_max_pos_entrada"],
            tp1_executado=estado["tp1_executado"],
            trailing_ativo=estado["trailing_ativo"],
            regime=sinal.regime,
            tendencia_macro=sinal.tendencia_macro,
            adx=sinal.adx,
            macd_momentum=sinal.macd_momentum,
            tendencia_ema=sinal.tendencia_ema,
        )
        if saida.vender:
            if saida.novo_tp1_executado:
                estado["tp1_executado"] = True
            if saida.novo_trailing_ativo:
                estado["trailing_ativo"] = True
            _executar_venda(cliente, sinal, saida.fracao_vender, saida.motivo)
            _resumo_estado()
            return

    # ── DECISÃO TÉCNICA ───────────────────────────────────────────────────────
    if sinal.acao == "COMPRAR":
        _executar_compra(cliente, sinal)
    elif sinal.acao == "VENDER":
        # Venda técnica (sem stop/TP forçado) — vende tudo
        if estado["btc_acumulado"] > 0:
            _executar_venda(cliente, sinal, fracao=1.0, motivo="Sinal técnico de venda")
        else:
            log.debug("Sinal de venda mas sem posição aberta — ignorando.")
    else:
        log.debug("Aguardando… | %s", sinal.motivos[0] if sinal.motivos else "")

    _resumo_estado()
    # (controle de cotas removido — bot continua rodando enquanto houver BRL
    #  ou BTC; sem parada automática por "todas cotas usadas")


def _sair(sig, frame):
    log.info("Sinal %s recebido. Salvando estado e finalizando…", sig)
    _persistir()
    estado["rodando"] = False


def _arredondar_quota(valor: float) -> float:
    """Arredonda QUOTA_BRL pra um número 'limpo' que faça sentido visualmente."""
    if valor < 20:
        return round(valor, 2)         # ex: R$ 10.34
    if valor < 100:
        return round(valor)            # ex: R$ 25
    if valor < 1000:
        return round(valor / 5) * 5    # ex: R$ 50, 75, 200
    return round(valor / 50) * 50      # ex: R$ 1000, 1050, 1500


def _atualizar_saldo_total(cliente: ExchangeClient) -> None:
    """
    Atualiza config.SALDO lendo a corretora E ajusta config.QUOTA_BRL
    dinamicamente — quota tem TAMANHO proporcional ao SALDO:

       QUOTA_BRL = max(min_notional, SALDO / NUM_QUOTAS_ALVO)

    Mais saldo → cotas maiores. Menos saldo → cotas menores (limitadas pelo
    mínimo da exchange). NUM_QUOTAS_ALVO é a granularidade desejada (default 20).
    """
    if config.MODO_SIMULACAO:
        return
    try:
        brl_real = cliente.saldo_moeda("BRL")
        btc_real = cliente.saldo_moeda("BTC")
        preco    = float(cliente.ticker().get("last_price") or 0)
        btc_em_brl = btc_real * preco
        novo_saldo = brl_real + btc_em_brl
        min_n      = cliente.min_notional(config.PAR)
    except Exception as exc:
        log.warning("Não foi possível ler saldo: %s — mantendo SALDO=%.2f", exc, config.SALDO)
        return

    if abs(novo_saldo - config.SALDO) > 0.50:
        log.info(
            "💰 SALDO atualizado: R$%.2f → R$%.2f (BRL %.2f + BTC %.8f×R$%.2f=R$%.2f)",
            config.SALDO, novo_saldo, brl_real, btc_real, preco, btc_em_brl,
        )
        _evento_dash(
            f"SALDO total R${config.SALDO:,.2f} → R${novo_saldo:,.2f}",
            nivel="info", categoria="sistema",
        )
        config.SALDO = novo_saldo

    # Calcula QUOTA_BRL alvo (dinâmico conforme SALDO)
    quota_alvo = max(min_n, novo_saldo / max(1, config.NUM_QUOTAS_ALVO))
    quota_alvo = _arredondar_quota(quota_alvo)

    if abs(quota_alvo - config.QUOTA_BRL) > 0.01:
        log.info(
            "💵 QUOTA_BRL ajustada: R$%.2f → R$%.2f  (SALDO R$%.2f / alvo %d cotas)",
            config.QUOTA_BRL, quota_alvo, novo_saldo, config.NUM_QUOTAS_ALVO,
        )
        config.QUOTA_BRL = quota_alvo


def _sincronizar_saldo_brl(cliente: ExchangeClient) -> None:
    """
    A cada ciclo:
      1. Atualiza SALDO total (info).
      2. Calcula quotas livres reais com base no BRL na corretora.
      3. Se há mais BRL do que NUM_QUOTAS atual comporta, EXPANDE NUM_QUOTAS
         pra usar o capital ocioso — desde que cada cota nova continue ≥
         min_notional (garantido porque QUOTA_BRL já está acima do mínimo).
      4. Se há menos (saque/perda), reduz quotas_disponiveis (mas não NUM_QUOTAS
         — em uso continua válido).
    """
    if config.MODO_SIMULACAO:
        return
    _atualizar_saldo_total(cliente)
    try:
        brl_real = cliente.saldo_moeda("BRL")
        if config.QUOTA_BRL <= 0:
            return
        min_notional = cliente.min_notional(config.PAR)
    except Exception as exc:
        log.warning("Não foi possível sincronizar quotas: %s", exc)
        return

    # Quantas cotas adicionais o BRL livre cabe (cada uma de QUOTA_BRL)
    quotas_disp_real = int(brl_real / config.QUOTA_BRL)
    em_uso           = max(0, config.NUM_QUOTAS - estado["quotas_disponiveis"])
    novo_total       = em_uso + quotas_disp_real

    mudou = False

    # Expandir? Cresce só se cada nova cota é viável (QUOTA_BRL ≥ min_notional)
    if novo_total > config.NUM_QUOTAS and config.QUOTA_BRL >= min_notional:
        extras = novo_total - config.NUM_QUOTAS
        log.info(
            "📈 Capital ocioso detectado: +%d cota(s) — NUM_QUOTAS %d → %d "
            "(BRL livre R$%.2f / cota R$%.2f)",
            extras, config.NUM_QUOTAS, novo_total, brl_real, config.QUOTA_BRL,
        )
        _evento_dash(
            f"+{extras} cota(s) liberada(s) por capital ocioso · total {novo_total}",
            nivel="info", categoria="sistema",
        )
        config.NUM_QUOTAS = novo_total
        estado["num_quotas"] = novo_total   # persistido no DB pra sobreviver a restart
        mudou = True

    if quotas_disp_real != estado["quotas_disponiveis"]:
        # Mudança de cotas é frequente entre compras/vendas — DEBUG no arquivo;
        # o estado total aparece no painel COTAS do dashboard em tempo real.
        log.debug(
            "Quotas livres sincronizadas: %d → %d  ·  BRL R$%.2f / cota R$%.2f",
            estado["quotas_disponiveis"], quotas_disp_real, brl_real, config.QUOTA_BRL,
        )
        estado["quotas_disponiveis"] = quotas_disp_real
        mudou = True

    # PERSISTE — senão _recarregar_estado_do_banco no próximo ciclo pisa em cima
    if mudou:
        _persistir()

    # Aviso quando há sobra que não cabe numa cota nova (< QUOTA_BRL mas pode estar > min_notional)
    sobra = brl_real - quotas_disp_real * config.QUOTA_BRL
    if quotas_disp_real == 0 and brl_real >= min_notional and brl_real < config.QUOTA_BRL:
        log.warning(
            "💤 R$%.2f livre na corretora ≥ mínimo R$%.2f mas < QUOTA_BRL R$%.2f — capital ocioso.",
            brl_real, min_notional, config.QUOTA_BRL,
        )
    elif sobra >= min_notional:
        log.debug("Sobra de R$%.2f na corretora (< QUOTA_BRL R$%.2f).", sobra, config.QUOTA_BRL)


def _ajustar_quota_ao_minimo(cliente: ExchangeClient) -> None:
    minimo = cliente.min_notional(config.PAR)
    if config.QUOTA_BRL < minimo:
        quotas_possiveis = max(1, int(config.SALDO // minimo))
        nova_quota = round(config.SALDO / quotas_possiveis, 2)
        log.warning(
            "Quota R$%.2f abaixo do mínimo da exchange (R$%.2f). "
            "Ajustando para R$%.2f (%d quotas).",
            config.QUOTA_BRL, minimo, nova_quota, quotas_possiveis,
        )
        config.QUOTA_BRL  = nova_quota
        config.NUM_QUOTAS = quotas_possiveis
        estado["quotas_disponiveis"] = quotas_possiveis
    else:
        log.info("Quota R$%.2f ≥ mínimo da exchange R$%.2f — OK.", config.QUOTA_BRL, minimo)


def main():
    signal.signal(signal.SIGINT,  _sair)
    signal.signal(signal.SIGTERM, _sair)

    db.inicializar()
    _carregar_estado_do_banco()

    # Servidor WS interno (dashboard conecta nele) — sobe antes do loop pra
    # que clientes possam se conectar enquanto o bot estiver vivo.
    if config.BOT_WS_SERVIDOR:
        try:
            ws_pub.iniciar(host=config.BOT_WS_HOST, port=config.BOT_WS_PORT)
            ws_pub.registrar_handler(_comando_dashboard)
            _publicar_config_ws()
        except Exception as exc:
            log.warning("Não foi possível iniciar servidor WS interno: %s", exc)

    modo = "SIMULAÇÃO" if config.MODO_SIMULACAO else "REAL"
    log.info("=" * 70)
    log.info("  CriptoBot v2 — Exchange: %s | Modo: %s", config.EXCHANGE.upper(), modo)
    log.info("  Par: %s | Saldo: R$%.2f | %d quotas de R$%.2f",
             config.PAR, config.SALDO, config.NUM_QUOTAS, config.QUOTA_BRL)
    log.info("  Intervalo: %ds | TP/SL: %s",
             config.INTERVALO_SEGUNDOS,
             f"ATR (×{config.ATR_TP_MULT}/×{config.ATR_SL_MULT}) + trailing ×{config.ATR_TRAILING_MULT}"
             if config.USAR_STOPS_ATR else
             f"{config.TAKE_PROFIT_PCT}% / {config.STOP_LOSS_PCT}%")
    log.info("  DCA escalonado: %s | Macro EMA200 %s | IA moduladora: %s",
             config.DCA_ESCALONADO, config.INTERVALO_MACRO, config.USAR_IA)
    log.info("=" * 70)
    _evento_dash(
        f"Bot iniciado · {config.EXCHANGE.upper()} · {modo} · "
        f"R${config.SALDO:,.2f} · ciclo {config.INTERVALO_SEGUNDOS}s",
        nivel="info", categoria="sistema",
    )

    cliente: ExchangeClient
    if config.EXCHANGE == "binance":
        if not config.BINANCE_API_KEY or not config.BINANCE_API_SECRET:
            if not config.MODO_SIMULACAO:
                log.critical("BINANCE_API_KEY/SECRET não configurados!")
                sys.exit(1)
            log.warning("Binance: chaves ausentes – modo simulação ativo.")
        cliente = BinanceClient()
        # Liga stream de ticker em tempo real (público, sem auth).
        if config.USAR_WEBSOCKET:
            try:
                cliente.iniciar_websocket(config.PAR)
            except Exception as exc:
                log.warning("Falha ao iniciar WebSocket Binance: %s — usando só REST", exc)
    else:
        if not config.API_KEY or not config.API_SECRET:
            if not config.MODO_SIMULACAO:
                log.critical("FOXBIT_API_KEY/SECRET não configurados!")
                sys.exit(1)
            log.warning("Foxbit: chaves ausentes – modo simulação ativo.")
        cliente = FoxbitClient()

    # Atualiza SALDO a partir da corretora (BRL livre + custo de posições abertas)
    _atualizar_saldo_total(cliente)
    _ajustar_quota_ao_minimo(cliente)
    # Cacheia min_notional da exchange — usado pelas vendas/blocos pra
    # evitar dust. Lê uma vez aqui; raramente muda.
    _min_notional(cliente)

    # ── Seed do `total_deposito` em primeira execução ────────────────────────
    # SQL idempotente: insere APENAS se a chave não existe (INSERT OR IGNORE).
    # Seguro chamar em todo boot — só faz efeito uma vez, quando o DB ainda
    # não tem o registro de `total_deposito`.
    try:
        brl_inicial = cliente.saldo_moeda("BRL")
        if db.seed_total_deposito(brl_inicial):
            estado["total_deposito"] = brl_inicial
            log.info("💰 Seed total_deposito = R$%.2f (saldo BRL Binance no boot)",
                     brl_inicial)
            _evento_dash(
                f"Marco zero · total_deposito = R${brl_inicial:,.2f}",
                nivel="info", categoria="sistema",
            )
        # Marco zero pros cursores de auto-detecção (depósitos E saques).
        # Idempotente — só efetua na 1ª vez. Operações anteriores ao marco
        # NÃO são re-importadas (depósitos antigos já contam no seed acima;
        # saques antigos não importam porque o saldo atual já reflete eles).
        agora_ms = int(time.time() * 1000)
        if db.seed_ultimo_deposito_ts(agora_ms):
            estado["ultimo_deposito_ts"] = agora_ms
            log.info("💵 Marco zero do cursor de depósitos = %d ms", agora_ms)
        if db.seed_ultimo_saque_ts(agora_ms):
            estado["ultimo_saque_ts"] = agora_ms
            log.info("💸 Marco zero do cursor de saques = %d ms", agora_ms)
    except Exception as exc:
        log.warning("Falha ao seed total_deposito / cursores: %s", exc)

    # Verificação imediata de depósitos E saques — pega qualquer movimento
    # que aconteceu enquanto o bot estava parado.
    try:
        _verificar_depositos_novos(cliente)
    except Exception as exc:
        log.warning("Verificação inicial de depósitos falhou: %s", exc)
    try:
        _verificar_saques_novos(cliente)
    except Exception as exc:
        log.warning("Verificação inicial de saques falhou: %s", exc)

    # Limpa blocos "poeira" (resto < min_notional) deixados por splits antigos
    # — esses blocos não conseguem ser vendidos individualmente e bloqueiam o
    # bot quando max-exposure trava as compras.
    try:
        preco_inicial = float(cliente.ticker().get("last_price") or 0)
        if preco_inicial > 0:
            mn = _min_notional()
            limpos = db.limpar_blocos_dust(preco_inicial, mn)
            if limpos:
                total_btc  = sum(l["btc"] for l in limpos)
                total_brl  = sum(l["valor"] for l in limpos)
                log.warning(
                    "🧹 %d bloco(s) dust limpo(s) (< R$%.2f cada): %.8f BTC ≈ R$%.2f. "
                    "Saem da lista de blocos vendáveis; BTC físico segue no estado.",
                    len(limpos), mn, total_btc, total_brl,
                )
                _evento_dash(
                    f"{len(limpos)} bloco(s) dust limpo(s) · {total_btc:.6f} BTC (~R${total_brl:.2f})",
                    nivel="info", categoria="sistema",
                )
    except Exception as exc:
        log.warning("Falha ao limpar blocos dust: %s", exc)

    try:
        ticker = cliente.ticker()
        preco_btc  = float(ticker.get("last_price", 0))
        brl_real   = cliente.saldo_moeda("BRL")
        btc_real   = cliente.saldo_moeda("BTC")
        btc_em_brl = btc_real * preco_btc
        log.info("-" * 70)
        log.info("  SALDO REAL DA CONTA (%s)", config.EXCHANGE.upper())
        log.info("  BRL: R$%.2f | BTC: %.8f ≈ R$%.2f | Total: R$%.2f | BTC/BRL: R$%.2f",
                 brl_real, btc_real, btc_em_brl, brl_real + btc_em_brl, preco_btc)
        log.info("-" * 70)
    except Exception as exc:
        log.warning("Não foi possível buscar saldo real: %s", exc)

    # Reconciliação com a corretora — fonte de verdade
    try:
        _reconciliar_com_corretora(cliente)
    except Exception as exc:
        log.error("Falha na reconciliação: %s — continuando assim mesmo", exc)

    # Relatório de performance histórica
    try:
        imprimir_relatorio(saldo_inicial=config.SALDO)  # SALDO atual como base de % retorno
    except Exception as exc:
        log.warning("Erro ao gerar relatório: %s", exc)

    _sincronizar_saldo_brl(cliente)

    while estado["rodando"]:
        _ciclo(cliente)
        if not estado["rodando"]:
            break
        log.debug("Aguardando %ds…", config.INTERVALO_SEGUNDOS)
        for _ in range(max(config.INTERVALO_SEGUNDOS // 5, 1)):
            if not estado["rodando"]:
                break
            time.sleep(5)

    _persistir()
    try:
        if hasattr(cliente, "parar_websocket"):
            cliente.parar_websocket()
    except Exception:
        pass
    try:
        ws_pub.parar()
    except Exception:
        pass
    log.info("Bot encerrado. Lucro total: R$%.2f", estado["lucro_realizado"])
    _evento_dash(
        f"Bot encerrado · lucro total R${estado['lucro_realizado']:+,.2f}",
        nivel="info", categoria="sistema",
    )


if __name__ == "__main__":
    main()
