"""
Banco de dados SQLite local para persistência do estado do bot.

Tabelas:
  estado   – chave/valor do estado atual (preço médio, BTC acumulado, etc.)
  compras  – histórico de cada quota comprada
  vendas   – histórico de cada venda executada
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

DB_PATH = "criptobot.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS estado (
    chave TEXT PRIMARY KEY,
    valor TEXT
);

CREATE TABLE IF NOT EXISTS compras (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange         TEXT    NOT NULL,
    par              TEXT    NOT NULL,
    preco_unitario   REAL    NOT NULL,
    brl_gasto        REAL    NOT NULL,
    btc_recebido     REAL    NOT NULL,
    taxa_pct         REAL    NOT NULL,
    timestamp        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS vendas (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange            TEXT    NOT NULL,
    par                 TEXT    NOT NULL,
    preco_unitario      REAL    NOT NULL,
    btc_vendido         REAL    NOT NULL,
    brl_recebido        REAL    NOT NULL,
    preco_medio_compra  REAL    NOT NULL,
    lucro_brl           REAL    NOT NULL,
    motivo              TEXT    NOT NULL,
    taxa_pct            REAL    NOT NULL,
    timestamp           TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS ordens_pendentes (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange          TEXT    NOT NULL,
    par               TEXT    NOT NULL,
    lado              TEXT    NOT NULL,        -- BUY | SELL
    tipo              TEXT    NOT NULL,        -- LIMIT
    order_id          TEXT    NOT NULL UNIQUE, -- id retornado pela exchange
    preco             REAL    NOT NULL,
    quantidade_base   REAL    NOT NULL,        -- BTC
    quantidade_quote  REAL    NOT NULL,        -- BRL alvo
    cotas             INTEGER NOT NULL,        -- nº de cotas alocadas
    status            TEXT    NOT NULL,        -- NEW | PARTIALLY_FILLED | ...
    motivo_venda      TEXT,                    -- usado quando lado=SELL
    criada_em         TEXT    NOT NULL,
    atualizada_em     TEXT    NOT NULL
);

-- Blocos = unidades discretas de capital em posição.
-- Cada COMPRA cria 1 bloco; cada VENDA fecha N blocos (FIFO).
-- Permite rastrear individualmente o ciclo de vida compra→venda.
CREATE TABLE IF NOT EXISTS blocos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    compra_id    INTEGER NOT NULL,
    brl_gasto    REAL    NOT NULL,
    btc          REAL    NOT NULL,
    preco_compra REAL    NOT NULL,
    aberto_em    TEXT    NOT NULL,
    venda_id     INTEGER,        -- NULL se ainda aberto
    fechado_em   TEXT,
    preco_venda  REAL,
    pnl_brl      REAL,
    FOREIGN KEY (compra_id) REFERENCES compras(id),
    FOREIGN KEY (venda_id)  REFERENCES vendas(id)
);
CREATE INDEX IF NOT EXISTS idx_blocos_aberto ON blocos(venda_id) WHERE venda_id IS NULL;

-- Predições (análise técnica + parecer IA) salvas a cada ciclo do bot.
-- Mantém histórico pra futuras métricas de qualidade (IA acertou?).
CREATE TABLE IF NOT EXISTS predicoes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       TEXT    NOT NULL,
    acao            TEXT    NOT NULL,
    score_compra    INTEGER,
    score_venda     INTEGER,
    score_min_compra INTEGER,
    score_min_venda INTEGER,
    preco           REAL,
    rsi             REAL,
    atr             REAL,
    atr_pct         REAL,
    adx             REAL,
    regime          TEXT,
    tendencia_macro TEXT,
    tendencia_ema   TEXT,
    macd_momentum   TEXT,
    preco_vs_bb     TEXT,
    motivos_json    TEXT,
    parecer_ia      TEXT,
    usar_ia         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_predicoes_ts ON predicoes(timestamp DESC);
"""


@contextmanager
def _conn():
    con = sqlite3.connect(DB_PATH, timeout=10.0)
    con.row_factory = sqlite3.Row
    # WAL = melhor concorrência (dashboard + bot acessam simultâneo).
    # synchronous=NORMAL: garante durabilidade boa sem fsync a cada write.
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA foreign_keys=ON")
    except Exception:
        pass  # PRAGMAs falham silenciosamente em casos extremos, segue
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def inicializar():
    """Cria as tabelas se ainda não existirem e aplica migrations leves."""
    with _conn() as con:
        con.executescript(SCHEMA)
        # Migration: order_id (idempotência) nas tabelas compras e vendas
        for tabela in ("compras", "vendas"):
            try:
                cols = [r[1] for r in con.execute(f"PRAGMA table_info({tabela})").fetchall()]
                if "order_id" not in cols:
                    con.execute(f"ALTER TABLE {tabela} ADD COLUMN order_id TEXT")
                    con.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{tabela}_order_id "
                        f"ON {tabela}(order_id) WHERE order_id IS NOT NULL"
                    )
            except Exception:
                pass
    # Migra compras antigas sem bloco — cria 1 bloco retroativo por compra aberta
    try:
        migrar_compras_para_blocos()
    except Exception:
        pass


# ── Estado persistente ────────────────────────────────────────────────────────

def salvar_estado(estado: dict):
    """Persiste o dict de estado no banco (chave → valor como texto)."""
    with _conn() as con:
        for chave, valor in estado.items():
            con.execute(
                "INSERT INTO estado (chave, valor) VALUES (?, ?) "
                "ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor",
                (chave, str(valor)),
            )


def seed_total_deposito(valor: float) -> bool:
    """Insere `total_deposito = valor` APENAS se a chave ainda não existe na
    tabela estado. Idempotente: chamável a cada boot — só faz efeito na 1ª vez
    (DB vazio / sem registro do campo). Retorna True se realmente inseriu,
    False se já existia.
    """
    with _conn() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO estado (chave, valor) VALUES (?, ?)",
            ("total_deposito", str(float(valor))),
        )
        return cur.rowcount > 0


def seed_ultimo_deposito_ts(ts_ms: int) -> bool:
    """Análogo a seed_total_deposito mas pra `ultimo_deposito_ts` — marco
    inicial da reconciliação automática de depósitos. Tipicamente seeded com
    `now_ms` no primeiro boot, pra que depósitos antigos (anteriores ao bot)
    NÃO sejam re-importados (já contam no seed de total_deposito).
    Idempotente: só insere se ainda não existe.
    """
    with _conn() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO estado (chave, valor) VALUES (?, ?)",
            ("ultimo_deposito_ts", str(int(ts_ms))),
        )
        return cur.rowcount > 0


def seed_ultimo_saque_ts(ts_ms: int) -> bool:
    """Seed idempotente do cursor de saques. Idem semântica do de depósitos."""
    with _conn() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO estado (chave, valor) VALUES (?, ?)",
            ("ultimo_saque_ts", str(int(ts_ms))),
        )
        return cur.rowcount > 0


def carregar_estado() -> Optional[dict]:
    """
    Lê o estado salvo do banco.
    Retorna None se o banco estiver vazio (primeira execução).
    """
    with _conn() as con:
        rows = con.execute("SELECT chave, valor FROM estado").fetchall()
    if not rows:
        return None

    raw = {r["chave"]: r["valor"] for r in rows}

    return {
        "rodando":                 True,
        "quotas_disponiveis":      int(raw.get("quotas_disponiveis", 0)),
        "num_quotas":              int(raw.get("num_quotas", 0)),  # 0 = usa config default
        "brl_investido":           float(raw.get("brl_investido", 0)),
        "btc_acumulado":           float(raw.get("btc_acumulado", 0)),
        "preco_medio":             float(raw.get("preco_medio", 0)),
        "total_compras":           int(raw.get("total_compras", 0)),
        "total_vendas":            int(raw.get("total_vendas", 0)),
        "lucro_realizado":         float(raw.get("lucro_realizado", 0)),
        "ciclo":                   int(raw.get("ciclo", 0)),
        # Soma acumulada de tudo que o usuário JÁ DEPOSITOU na corretora.
        # Iniciado no primeiro boot com o saldo BRL atual da Binance; depois
        # cresce conforme o usuário registrar novos depósitos manualmente.
        "total_deposito":          float(raw.get("total_deposito", 0)),
        # Maior `insertTime` (em ms) de depósito já reconciliado com a Binance.
        # Próxima consulta usa startTime = ultimo_deposito_ts + 1 pra pegar só
        # depósitos novos.
        "ultimo_deposito_ts":      int(raw.get("ultimo_deposito_ts", 0) or 0),
        # Soma de tudo que o usuário sacou da corretora (preenchido pela
        # verificação automática contra /sapi/v1/capital/withdraw/history).
        "total_saque":             float(raw.get("total_saque", 0) or 0),
        # Cursor incremental análogo ao de depósitos.
        "ultimo_saque_ts":         int(raw.get("ultimo_saque_ts", 0) or 0),
        # Gestão de saída avançada
        "preco_max_pos_entrada":   float(raw.get("preco_max_pos_entrada", 0)),
        "tp1_executado":           raw.get("tp1_executado", "False").lower() == "true",
        "trailing_ativo":          raw.get("trailing_ativo", "False").lower() == "true",
    }


# ── Registro de operações ─────────────────────────────────────────────────────

def registrar_compra(
    exchange: str,
    par: str,
    preco: float,
    brl_gasto: float,
    btc_recebido: float,
    taxa_pct: float = 0.1,
) -> int:
    """Insere compra e retorna o id da row criada."""
    ts = datetime.now().isoformat(timespec="seconds")
    with _conn() as con:
        cur = con.execute(
            """INSERT INTO compras
               (exchange, par, preco_unitario, brl_gasto, btc_recebido, taxa_pct, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (exchange, par, preco, brl_gasto, btc_recebido, taxa_pct, ts),
        )
        compra_id = cur.lastrowid
        # Cria bloco vinculado à compra
        con.execute(
            """INSERT INTO blocos
               (compra_id, brl_gasto, btc, preco_compra, aberto_em)
               VALUES (?, ?, ?, ?, ?)""",
            (compra_id, brl_gasto, btc_recebido, preco, ts),
        )
        return compra_id


def registrar_venda(
    exchange: str,
    par: str,
    preco: float,
    btc_vendido: float,
    brl_recebido: float,
    preco_medio_compra: float,
    lucro_brl: float,
    motivo: str,
    taxa_pct: float = 0.1,
    min_notional: float = 0.0,
) -> int:
    """Insere venda, fecha blocos FIFO cobrindo o BTC vendido, retorna venda_id.

    `min_notional` é propagado para `fechar_blocos` pra evitar criação de
    blocos "poeira" (resto < min_notional) ao dividir.
    """
    ts = datetime.now().isoformat(timespec="seconds")
    with _conn() as con:
        cur = con.execute(
            """INSERT INTO vendas
               (exchange, par, preco_unitario, btc_vendido, brl_recebido,
                preco_medio_compra, lucro_brl, motivo, taxa_pct, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (exchange, par, preco, btc_vendido, brl_recebido,
             preco_medio_compra, lucro_brl, motivo, taxa_pct, ts),
        )
        venda_id = cur.lastrowid
    # Fecha blocos (FIFO) — em transação separada porque fechar_blocos abre _conn próprio
    try:
        fechar_blocos(btc_vendido, venda_id, preco, ts, min_notional=min_notional)
    except Exception:
        pass
    return venda_id


# ── Relatórios ────────────────────────────────────────────────────────────────

def posicao_atual() -> dict:
    """
    Calcula brl_investido, btc_acumulado e preco_medio diretamente do
    histórico de transações (compras desde a última venda).
    Fonte de verdade: tabelas compras/vendas, não o estado acumulado.
    """
    with _conn() as con:
        ultima_venda = con.execute(
            "SELECT MAX(timestamp) as ts FROM vendas"
        ).fetchone()["ts"]

        if ultima_venda:
            row = con.execute(
                "SELECT COALESCE(SUM(brl_gasto),0) as brl, "
                "COALESCE(SUM(btc_recebido),0) as btc "
                "FROM compras WHERE timestamp > ?",
                (ultima_venda,),
            ).fetchone()
        else:
            row = con.execute(
                "SELECT COALESCE(SUM(brl_gasto),0) as brl, "
                "COALESCE(SUM(btc_recebido),0) as btc FROM compras"
            ).fetchone()

    brl = row["brl"]
    btc = row["btc"]
    return {
        "brl_investido": brl,
        "btc_acumulado": btc,
        "preco_medio": brl / btc if btc > 0 else 0.0,
    }


def resumo() -> dict:
    """Retorna totais consolidados do histórico."""
    with _conn() as con:
        c = con.execute(
            "SELECT COUNT(*) as n, COALESCE(SUM(brl_gasto),0) as brl, "
            "COALESCE(SUM(btc_recebido),0) as btc FROM compras"
        ).fetchone()
        v = con.execute(
            "SELECT COUNT(*) as n, COALESCE(SUM(brl_recebido),0) as brl, "
            "COALESCE(SUM(lucro_brl),0) as lucro FROM vendas"
        ).fetchone()
    return {
        "total_compras":     c["n"],
        "brl_total_comprado": c["brl"],
        "btc_total_comprado": c["btc"],
        "total_vendas":      v["n"],
        "brl_total_vendido":  v["brl"],
        "lucro_total":       v["lucro"],
    }


def compras_abertas() -> list[dict]:
    """
    Retorna todas as compras ainda abertas (desde a última venda).
    Cada item representa uma quota individualmente.
    """
    with _conn() as con:
        ultima_venda = con.execute(
            "SELECT MAX(timestamp) as ts FROM vendas"
        ).fetchone()["ts"]

        if ultima_venda:
            rows = con.execute(
                "SELECT id, preco_unitario, brl_gasto, btc_recebido, timestamp "
                "FROM compras WHERE timestamp > ? ORDER BY timestamp",
                (ultima_venda,),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id, preco_unitario, brl_gasto, btc_recebido, timestamp "
                "FROM compras ORDER BY timestamp"
            ).fetchall()
    return [dict(r) for r in rows]


# ── Blocos (capital em posição) ──────────────────────────────────────────────

def criar_bloco(compra_id: int, brl_gasto: float, btc: float,
                preco_compra: float, timestamp: Optional[str] = None) -> int:
    """Cria um bloco aberto após uma compra. Retorna o id."""
    ts = timestamp or datetime.now().isoformat(timespec="seconds")
    with _conn() as con:
        cur = con.execute(
            """INSERT INTO blocos
               (compra_id, brl_gasto, btc, preco_compra, aberto_em)
               VALUES (?, ?, ?, ?, ?)""",
            (compra_id, brl_gasto, btc, preco_compra, ts),
        )
        return cur.lastrowid


def blocos_abertos() -> list[dict]:
    """Blocos atualmente em posição (não vendidos), ordenados por idade (FIFO)."""
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM blocos WHERE venda_id IS NULL ORDER BY id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def fechar_blocos_especificos(bloco_ids: list[int], venda_id: int,
                                preco_venda: float,
                                timestamp: Optional[str] = None) -> list[dict]:
    """Fecha blocos por ID específico (não FIFO). Útil pra vender blocos em lucro."""
    if not bloco_ids:
        return []
    ts = timestamp or datetime.now().isoformat(timespec="seconds")
    fechados: list[dict] = []
    with _conn() as con:
        for bid in bloco_ids:
            row = con.execute(
                "SELECT * FROM blocos WHERE id=? AND venda_id IS NULL", (bid,)
            ).fetchone()
            if not row:
                continue
            btc_b = row["btc"]; brl_b = row["brl_gasto"]
            pnl = btc_b * preco_venda - brl_b
            con.execute(
                "UPDATE blocos SET venda_id=?, fechado_em=?, preco_venda=?, pnl_brl=? "
                "WHERE id=?",
                (venda_id, ts, preco_venda, pnl, bid),
            )
            fechados.append({
                "id": bid, "compra_id": row["compra_id"],
                "brl_gasto": brl_b, "btc": btc_b,
                "preco_compra": row["preco_compra"],
                "preco_venda": preco_venda, "pnl_brl": pnl,
            })
    return fechados


def limpar_blocos_dust(preco_atual: float, min_notional: float,
                        timestamp: Optional[str] = None,
                        exchange: str = "binance",
                        par: str = "BTCBRL") -> list[dict]:
    """
    Fecha qualquer bloco aberto cujo valor atual (btc × preco_atual) seja
    menor que `min_notional` — esses blocos são "poeira" inviável de vender
    individualmente (sobras de splits passados que ficaram presos).

    Marca como fechado a preco_atual com pnl calculado. NÃO há venda real
    na corretora; o BTC físico continua no estado (será exitado via stop/
    trailing/sell-all junto com o resto). Pra respeitar a FK blocos→vendas,
    insere uma venda sintética por execução com motivo="Dust cleanup".

    Retorna lista dos blocos limpos (pra logar/notificar).
    """
    if preco_atual <= 0 or min_notional <= 0:
        return []
    ts = timestamp or datetime.now().isoformat(timespec="seconds")
    limpos: list[dict] = []
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM blocos WHERE venda_id IS NULL"
        ).fetchall()

        # Filtra só os blocos dust
        dust_rows = []
        for r in rows:
            btc = r["btc"] or 0
            valor = btc * preco_atual
            if valor < min_notional:
                dust_rows.append((r, btc, valor))

        if not dust_rows:
            return []

        # Insere uma venda sintética pra cobrir TODOS os dust desta execução.
        # btc_vendido = soma dust, brl_recebido = 0 (nenhuma venda real aconteceu),
        # lucro_brl = -soma_brl_invested (perda total contábil do dust).
        total_btc = sum(b for _, b, _ in dust_rows)
        total_brl_inv = sum((r["brl_gasto"] or 0) for r, _, _ in dust_rows)
        cur = con.execute(
            """INSERT INTO vendas
               (exchange, par, preco_unitario, btc_vendido, brl_recebido,
                preco_medio_compra, lucro_brl, motivo, taxa_pct, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (exchange, par, preco_atual, total_btc, 0.0,
             0.0, -total_brl_inv,
             f"Dust cleanup ({len(dust_rows)} bloco(s))", 0.0, ts),
        )
        venda_sintetica_id = cur.lastrowid

        for r, btc, valor in dust_rows:
            pnl = valor - (r["brl_gasto"] or 0)
            con.execute(
                "UPDATE blocos SET venda_id=?, fechado_em=?, preco_venda=?, pnl_brl=? "
                "WHERE id=?",
                (venda_sintetica_id, ts, preco_atual, pnl, r["id"]),
            )
            limpos.append({
                "id": r["id"], "btc": btc, "brl_gasto": r["brl_gasto"],
                "preco_compra": r["preco_compra"], "valor": valor,
                "preco_atual": preco_atual, "pnl_brl": pnl,
            })
    return limpos


def blocos_fechados(limit: int = 100) -> list[dict]:
    """Últimos N blocos fechados (vendidos), mais recente primeiro."""
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM blocos WHERE venda_id IS NOT NULL "
            "ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def fechar_blocos(btc_a_cobrir: float, venda_id: int, preco_venda: float,
                  timestamp: Optional[str] = None,
                  min_notional: float = 0.0) -> list[dict]:
    """
    FIFO: marca blocos abertos como fechados até cobrir `btc_a_cobrir`.

    Quando uma venda parcial não cobre o último bloco inteiro, normalmente
    dividiríamos em dois (parte fechada + parte aberta). Se `min_notional`
    for informado e o resíduo aberto ficaria abaixo desse valor em BRL ao
    `preco_venda` atual, NÃO dividimos — fechamos o bloco inteiro (o resto
    é absorvido no fechamento). Isso garante que nenhum bloco fique com
    valor menor que `min_notional` — evita blocos "poeira" não-vendáveis.

    Retorna lista de blocos fechados (cada um com seu pnl_brl).
    """
    ts = timestamp or datetime.now().isoformat(timespec="seconds")
    fechados: list[dict] = []
    btc_restante = btc_a_cobrir

    with _conn() as con:
        abertos = con.execute(
            "SELECT * FROM blocos WHERE venda_id IS NULL ORDER BY id ASC"
        ).fetchall()

        for row in abertos:
            if btc_restante <= 1e-10:
                break
            bid       = row["id"]
            btc_b     = row["btc"]
            brl_b     = row["brl_gasto"]
            preco_b   = row["preco_compra"]
            compra_id = row["compra_id"]

            if btc_b <= btc_restante + 1e-10:
                # Fecha o bloco inteiro
                pnl = btc_b * preco_venda - brl_b
                con.execute(
                    "UPDATE blocos SET venda_id=?, fechado_em=?, preco_venda=?, pnl_brl=? "
                    "WHERE id=?",
                    (venda_id, ts, preco_venda, pnl, bid),
                )
                fechados.append({
                    "id": bid, "compra_id": compra_id,
                    "brl_gasto": brl_b, "btc": btc_b,
                    "preco_compra": preco_b, "preco_venda": preco_venda,
                    "pnl_brl": pnl,
                })
                btc_restante -= btc_b
            else:
                # Divide: parte fechada + parte aberta
                fr           = btc_restante / btc_b
                btc_fechado  = btc_restante
                brl_fechado  = brl_b * fr
                btc_restando = btc_b - btc_fechado
                brl_restando = brl_b - brl_fechado
                pnl          = btc_fechado * preco_venda - brl_fechado

                # ── Guard anti-dust ───────────────────────────────────────────
                # Se o pedaço que sobraria não atingiria o min_notional na
                # próxima venda, NÃO divide. Fecha o bloco inteiro.
                valor_residuo = btc_restando * preco_venda
                if min_notional > 0 and valor_residuo < min_notional:
                    pnl_total = btc_b * preco_venda - brl_b
                    con.execute(
                        "UPDATE blocos SET venda_id=?, fechado_em=?, preco_venda=?, pnl_brl=? "
                        "WHERE id=?",
                        (venda_id, ts, preco_venda, pnl_total, bid),
                    )
                    fechados.append({
                        "id": bid, "compra_id": compra_id,
                        "brl_gasto": brl_b, "btc": btc_b,
                        "preco_compra": preco_b, "preco_venda": preco_venda,
                        "pnl_brl": pnl_total,
                    })
                    # Marca tudo coberto — o "extra" foi absorvido (não
                    # gera bloco novo). Estate do bot é fonte de verdade pro
                    # BTC físico; a diferença é só na visão de FIFO.
                    btc_restante = 0
                    break

                # Atualiza o bloco original pra ser a parte FECHADA
                con.execute(
                    "UPDATE blocos SET btc=?, brl_gasto=?, venda_id=?, "
                    "fechado_em=?, preco_venda=?, pnl_brl=? WHERE id=?",
                    (btc_fechado, brl_fechado, venda_id, ts,
                     preco_venda, pnl, bid),
                )
                # Cria um novo bloco com o resto (parte aberta)
                con.execute(
                    """INSERT INTO blocos
                       (compra_id, brl_gasto, btc, preco_compra, aberto_em)
                       VALUES (?, ?, ?, ?, ?)""",
                    (compra_id, brl_restando, btc_restando, preco_b, row["aberto_em"]),
                )
                fechados.append({
                    "id": bid, "compra_id": compra_id,
                    "brl_gasto": brl_fechado, "btc": btc_fechado,
                    "preco_compra": preco_b, "preco_venda": preco_venda,
                    "pnl_brl": pnl,
                })
                btc_restante = 0

    return fechados


def migrar_compras_para_blocos():
    """
    Reconstrói TODA a tabela `blocos` a partir do histórico (compras + vendas).
    Só roda se houver compras E não houver blocos (idempotente).
    Algoritmo:
      1. Cria 1 bloco por compra
      2. Pra cada venda (em ordem cronológica), fecha blocos FIFO cobrindo o BTC vendido
    """
    with _conn() as con:
        n_blocos = con.execute("SELECT COUNT(*) as c FROM blocos").fetchone()["c"]
        if n_blocos > 0:
            return  # já tem blocos, não mexer
        compras = con.execute("SELECT * FROM compras ORDER BY id ASC").fetchall()
        if not compras:
            return
        # Cria 1 bloco por compra (todos abertos inicialmente)
        for c in compras:
            con.execute(
                """INSERT INTO blocos
                   (compra_id, brl_gasto, btc, preco_compra, aberto_em)
                   VALUES (?, ?, ?, ?, ?)""",
                (c["id"], c["brl_gasto"], c["btc_recebido"],
                 c["preco_unitario"], c["timestamp"]),
            )
    # Reaplica vendas em ordem pra fechar blocos historicamente
    with _conn() as con:
        vendas = con.execute("SELECT * FROM vendas ORDER BY id ASC").fetchall()
    for v in vendas:
        try:
            fechar_blocos(
                btc_a_cobrir=v["btc_vendido"],
                venda_id=v["id"],
                preco_venda=v["preco_unitario"],
                timestamp=v["timestamp"],
            )
        except Exception:
            pass


def todas_vendas() -> list[dict]:
    """Todas as vendas ordenadas — usado pelas métricas de performance."""
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM vendas ORDER BY timestamp"
        ).fetchall()
    return [dict(r) for r in rows]


def ultimas_compras(n: int = 10) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM compras ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
    return [dict(r) for r in rows]


def ultimas_vendas(n: int = 10) -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM vendas ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
    return [dict(r) for r in rows]


# ── Ordens pendentes (LIMIT em execução) ─────────────────────────────────────

def salvar_ordem_pendente(
    exchange: str,
    par: str,
    lado: str,
    order_id: str,
    preco: float,
    quantidade_base: float,
    quantidade_quote: float,
    cotas: int,
    motivo_venda: Optional[str] = None,
    tipo: str = "LIMIT",
    status: str = "NEW",
):
    agora = datetime.now().isoformat(timespec="seconds")
    with _conn() as con:
        con.execute(
            """INSERT INTO ordens_pendentes
               (exchange, par, lado, tipo, order_id, preco, quantidade_base,
                quantidade_quote, cotas, status, motivo_venda, criada_em, atualizada_em)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (exchange, par, lado, tipo, str(order_id), preco, quantidade_base,
             quantidade_quote, cotas, status, motivo_venda, agora, agora),
        )


def listar_ordens_pendentes() -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM ordens_pendentes ORDER BY criada_em"
        ).fetchall()
    return [dict(r) for r in rows]


def atualizar_status_ordem(order_id: str, status: str):
    agora = datetime.now().isoformat(timespec="seconds")
    with _conn() as con:
        con.execute(
            "UPDATE ordens_pendentes SET status=?, atualizada_em=? WHERE order_id=?",
            (status, agora, str(order_id)),
        )


def remover_ordem_pendente(order_id: str):
    with _conn() as con:
        con.execute("DELETE FROM ordens_pendentes WHERE order_id=?", (str(order_id),))


# ── Predições (análise técnica + IA por ciclo) ───────────────────────────────

import json as _json


def salvar_predicao(p: dict):
    """Grava uma predição (snapshot do sinal técnico) no histórico."""
    with _conn() as con:
        con.execute(
            """INSERT INTO predicoes
               (timestamp, acao, score_compra, score_venda, score_min_compra,
                score_min_venda, preco, rsi, atr, atr_pct, adx, regime,
                tendencia_macro, tendencia_ema, macd_momentum, preco_vs_bb,
                motivos_json, parecer_ia, usar_ia)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                p.get("timestamp", datetime.now().isoformat(timespec="seconds")),
                p["acao"], p.get("score_compra"), p.get("score_venda"),
                p.get("score_min_compra"), p.get("score_min_venda"),
                p.get("preco"), p.get("rsi"), p.get("atr"), p.get("atr_pct"),
                p.get("adx"), p.get("regime"), p.get("tendencia_macro"),
                p.get("tendencia_ema"), p.get("macd_momentum"), p.get("preco_vs_bb"),
                _json.dumps(p.get("motivos", []), ensure_ascii=False),
                p.get("parecer_ia"), 1 if p.get("usar_ia") else 0,
            ),
        )


def predicao_atual() -> Optional[dict]:
    """Última predição registrada. Retorna None se tabela vazia."""
    with _conn() as con:
        row = con.execute(
            "SELECT * FROM predicoes ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["motivos"] = _json.loads(d.get("motivos_json") or "[]")
    except Exception:
        d["motivos"] = []
    return d


def purgar_predicoes_antigas(manter: int = 1000):
    """Mantém apenas as N predições mais recentes."""
    with _conn() as con:
        con.execute(
            "DELETE FROM predicoes WHERE id NOT IN "
            "(SELECT id FROM predicoes ORDER BY id DESC LIMIT ?)",
            (manter,),
        )
