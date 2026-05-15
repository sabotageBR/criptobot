# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

CriptoBot v2 – DCA trading bot para BTC/BRL (**Binance** ou **Foxbit**) com:
- Stops e take-profits dinâmicos em **ATR**
- **Partial TP + trailing stop** (vende 50% no TP1, deixa o resto trailar)
- **DCA escalonado**: compra mais cotas quanto maior o dip vs preço médio
- Filtro macro **EMA200 4h** (não compra em downtrend forte)
- Detector de regime **ADX** (ajusta scoring entre tendência e lateralidade)
- IA local (Ollama / `deepseek-r1`) como **moduladora** (±score), não decisora
- Backtest histórico contra dados da Binance

## Comandos

```bash
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # configurar EXCHANGE, chaves, MODO_SIMULACAO

python bot.py                       # roda o loop principal
python backtest.py                  # 90 dias padrão
python backtest.py --dias 180       # mais histórico
python -c "from metrics import imprimir_relatorio; imprimir_relatorio(300)"  # ver performance do live

# IA opcional (bot fallback para score se Ollama offline)
# Modelo padrão atual: gemma2:2b (1.4 GB, ~2-5s/resposta)
ollama pull gemma2:2b && ollama serve
```

Sem testes formais ou linter. Validação acontece via `python backtest.py` (offline) e `MODO_SIMULACAO=true` (online).

## Arquitetura

Quatro camadas, todas a partir do loop em `bot.py:_ciclo`:

1. **ExchangeClient (`exchange_client.py`)** — interface abstrata; `binance_client.py` e `foxbit_client.py` a implementam. Seleção via env `EXCHANGE`. Quem editar um cliente deve manter paridade: mesmo formato de candles de 11 campos, `min_notional` real, `extrair_valores_ordem` retornando `{btc, brl, real}`.

2. **Estratégia (`strategy.py:avaliar`)** — calcula RSI, BB, EMA, MACD, **ATR**, **ADX**, **EMA200 macro**. Sempre na **vela FECHADA** (penúltima). Retorna `Sinal` com:
   - `acao` (COMPRAR/VENDER/AGUARDAR) decidida por score
   - `atr`, `regime`, `tendencia_macro` consumidos por `risk.py`
   - `compra_bloqueada_macro` quando preço < EMA200 4h × (1 − margem)

   IA (`ai_advisor.py`) é chamada DEPOIS dos scores e modula ±`IA_PESO_SCORE` se confiança ≥ `IA_CONFIANCA_MIN`. Ela **nunca inverte** a decisão técnica; só ajusta. Bot funciona sem Ollama.

3. **Gestão de risco (`risk.py`)** — **prioridade absoluta sobre o sinal técnico** em `bot.py:_ciclo`. Três funções:
   - `avaliar_saida(...)` retorna `DecisaoSaida(vender, fracao_vender, motivo)`:
     - Stop-loss em `ATR_SL_MULT × ATR` (ou %% fixo)
     - **TP1 parcial** (`TP1_VENDA_FRACAO`, default 50%) em `ATR_TP_MULT × ATR`
     - Após TP1: stop sobe pra **breakeven** + ativa **trailing stop** em `ATR_TRAILING_MULT × ATR` abaixo do máximo
   - `cotas_a_comprar(...)` retorna número de cotas para o ciclo (DCA escalonado: +1 cota a cada `DCA_DIP_THRESHOLD_PCT` % abaixo do preço médio, teto `DCA_MAX_COTAS_POR_CICLO`)
   - `atualizar_preco_maximo(...)` atualiza o pico usado pelo trailing

4. **Persistência (`database.py`)** — SQLite `criptobot.db`. Tabelas `estado` (chave/valor), `compras`, `vendas`. O histórico de operações é **fonte de verdade**; o dict `estado` é cache. Novos campos no estado para gestão de saída: `preco_max_pos_entrada`, `tp1_executado`, `trailing_ativo` — todos persistidos a cada operação para sobreviver a restart.

### Fluxo de um ciclo (`bot.py:_ciclo`)

```
1. _recarregar_estado_do_banco()  → estado é cache do DB
2. baixar candles 1h E 4h         → strategy.avaliar(candles, candles_macro)
3. SE há posição aberta:
     atualiza preco_max_pos_entrada
     consulta risk.avaliar_saida(...)
     SE vender → _executar_venda(fracao, motivo); RETURN
   (saída tem prioridade sobre sinal técnico)
4. sinal.acao == "COMPRAR" → _executar_compra (risk.cotas_a_comprar decide quantidade)
   sinal.acao == "VENDER"  → _executar_venda(fracao=1.0, "sinal técnico")
```

### Métricas e backtest

- **`metrics.py:imprimir_relatorio`** roda no startup do bot e mostra win-rate, profit factor, expectância, max drawdown sobre o histórico real. Alerta quando profit factor < 1.3.
- **`backtest.py`** baixa OHLCV da Binance e simula vela a vela usando `strategy.avaliar` + `risk` (mesmo código de produção). **IA é desligada** no backtest (não-determinística). Use para comparar parametrizações ANTES de rodar live.

### Convenções importantes

- Nomes e logs em **português** — manter padrão ao editar.
- Apenas `BTCBRL` é suportado (`config.PAR`, hardcoded).
- Precisão BTC truncada a 8 casas / `STEP=0.00001` (stepSize Binance/Foxbit).
- Taxas reais: Binance 0.10% (0.075% com BNB), Foxbit ~0.50% — configuradas em `config.TAXA_PCT`.
- `criptobot.db` está versionado com estado real — **não apague nem commit sem ciência**; renomear/mover para resetar.
- `CANDLES_LIMIT=250` é necessário para EMA200 — não reduzir.

### Parâmetros que mexem mais no PnL

Tunar com backtest, nesta ordem de impacto:
1. `ATR_TP_MULT` / `ATR_SL_MULT` — define o R:R. Default 4/2 → 1:2.
2. `ATR_TRAILING_MULT` — quão apertado o trailing. Default 2.5×ATR.
3. `TP1_VENDA_FRACAO` — quanto sai no TP1. Default 50%.
4. `DCA_DIP_THRESHOLD_PCT` — sensibilidade do DCA escalonado. Default 2%.
5. `SCORE_COMPRA_MIN` / `SCORE_VENDA_MIN` — seletividade dos sinais. Default 4/4.
6. `EMA200_MARGEM_PCT` — quão longe abaixo da EMA200 macro permitir compra. Default 2%.

Não tune com base no live — backteste primeiro.
