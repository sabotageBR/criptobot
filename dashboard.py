"""
Dashboard ao vivo do CriptoBot — estilo terminal trader cyberpunk.

Renderiza painéis com preço, saldo, order book, equity curve, indicadores
técnicos e últimas operações. Atualiza a cada N segundos.

Uso:
  python dashboard.py            # refresh padrão (3s)
  python dashboard.py --rate 1   # refresh 1s (cuidado com rate limit)
"""

import argparse
import json
import os
import select
import sys
import termios
import threading
import time
import tty
from datetime import datetime
from typing import Optional

from pyfiglet import Figlet
from rich import box
from rich.align import Align
from rich.columns import Columns
from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

import config
import database as db
import strategy
from binance_client import BinanceClient
from dashboard_ws_client import BotWSClient

# Cliente WS do bot — singleton. Iniciado em main() se config.BOT_WS_SERVIDOR.
_bot_ws: Optional[BotWSClient] = None

# ── Estado global de UI ──────────────────────────────────────────────────────
# recent_scroll: offset (em itens) da janela visível do painel RECENT.
#   0   → mostra os MAIS recentes (topo da lista)
#   1+  → desliza pra eventos mais antigos
_ui_state = {"ocultar": False, "timeframe": "30m", "paleta": "cyber",
             "recent_scroll": 0,
             "modal": None,           # None | "lucro_pct"
             "fullscreen": None,      # None | "log" | "paleta"
             "log_scroll": 0,         # offset em LINHAS (0 = última/baixo)
             "paleta_cursor": 0,      # índice na lista PALETAS dentro do picker
             "paleta_original": None} # paleta antes de abrir o picker

# Perfis de lucro mínimo por bloco (configurável em tempo real via tecla 'p').
# Ordem importa — é usada para mapear as teclas 1..4 no modal.
PERFIS_LUCRO = [
    ("1", 1.0, "AGRESSIVO",   "mais trades · ganho menor"),
    ("2", 1.5, "CONSERVADOR", "ganho moderado"),
    ("3", 2.0, "MÉDIO",       "equilíbrio risco/retorno"),
    ("4", 3.0, "ALTO",        "ganho grande · espera longa"),
]
# Sinaliza ao loop principal que houve interação de usuário (tecla pressionada).
# O loop usa .wait() em vez de sleep, e acorda imediatamente quando seta.
_evento_ui = threading.Event()
HIDE_FILE = "/tmp/criptobot_dashboard_hide"
# Preferências persistidas entre execuções (paleta, timeframe).
# Em ~/.criptobot_dashboard.json pra sobreviver a reboot.
ESTADO_FILE = os.path.expanduser("~/.criptobot_dashboard.json")


def _salvar_preferencias():
    """Persiste paleta, timeframe e estado de ocultar."""
    try:
        with open(ESTADO_FILE, "w") as f:
            json.dump({
                "paleta":    _ui_state.get("paleta", "cyber"),
                "timeframe": _ui_state.get("timeframe", "30m"),
                "ocultar":   bool(_ui_state.get("ocultar", False)),
            }, f)
    except Exception:
        pass


def _carregar_preferencias():
    """Restaura paleta, timeframe e ocultar da última sessão (se houver)."""
    if not os.path.exists(ESTADO_FILE):
        return
    try:
        with open(ESTADO_FILE) as f:
            data = json.load(f)
    except Exception:
        return
    pal = data.get("paleta")
    if pal in PALETAS:
        _ui_state["paleta"] = pal
        aplicar_paleta(pal)
    tf = data.get("timeframe")
    if tf in TIMEFRAMES:
        _ui_state["timeframe"] = tf
    if "ocultar" in data:
        _ui_state["ocultar"] = bool(data["ocultar"])
        # Sincroniza com o arquivo /tmp (toggle externo continua funcionando)
        if _ui_state["ocultar"]:
            try:
                open(HIDE_FILE, "w").close()
            except Exception:
                pass
        elif os.path.exists(HIDE_FILE):
            try:
                os.remove(HIDE_FILE)
            except Exception:
                pass

# Timeframes disponíveis no gráfico de preço — tecla 't' cicla entre eles.
# (intervalo_binance, num_velas, titulo)
TIMEFRAMES = ["10m", "30m", "1h", "1d"]
TIMEFRAME_INFO = {
    "10m": ("1m",  10,  "ÚLTIMOS 10 MIN"),
    "30m": ("1m",  30,  "ÚLTIMOS 30 MIN"),
    "1h":  ("1m",  60,  "ÚLTIMA 1 HORA"),
    "1d":  ("15m", 96,  "ÚLTIMO 1 DIA"),
}


def _sync_hide_from_file():
    _ui_state["ocultar"] = os.path.exists(HIDE_FILE)


def _toggle_hide():
    _ui_state["ocultar"] = not _ui_state["ocultar"]
    if _ui_state["ocultar"]:
        open(HIDE_FILE, "w").close()
    elif os.path.exists(HIDE_FILE):
        os.remove(HIDE_FILE)
    _salvar_preferencias()
    _evento_ui.set()


def _toggle_fullscreen_log():
    """Liga/desliga modo fullscreen do log."""
    atual = _ui_state.get("fullscreen")
    _ui_state["fullscreen"] = None if atual == "log" else "log"
    if _ui_state["fullscreen"] == "log":
        _ui_state["log_scroll"] = 0   # começa no fim (mais recente)
    _evento_ui.set()


def _fechar_fullscreen():
    if _ui_state.get("fullscreen"):
        _ui_state["fullscreen"] = None
        _evento_ui.set()


def _log_scroll(delta: int):
    """delta>0 → rola pra mais antigo. delta<0 → pra mais recente."""
    novo = max(0, _ui_state.get("log_scroll", 0) + delta)
    _ui_state["log_scroll"] = novo
    _evento_ui.set()


def _log_scroll_bottom():
    if _ui_state.get("log_scroll", 0) != 0:
        _ui_state["log_scroll"] = 0
        _evento_ui.set()


def _log_scroll_top():
    # Marcador "infinito" — o clamp em render_log_fullscreen reduz pro max real
    _ui_state["log_scroll"] = 10**9
    _evento_ui.set()


def _abrir_modal_lucro():
    _ui_state["modal"] = "lucro_pct"
    _evento_ui.set()


def _fechar_modal():
    if _ui_state.get("modal"):
        _ui_state["modal"] = None
        _evento_ui.set()


def _selecionar_perfil_lucro(idx: int):
    """idx ∈ 1..4 — envia comando ao bot e fecha modal."""
    try:
        _, valor, nome, _desc = PERFIS_LUCRO[idx - 1]
    except IndexError:
        return
    enviado = False
    if _bot_ws is not None:
        enviado = _bot_ws.send_cmd("set_lucro_pct", value=valor)
    _ui_state["modal_feedback"] = (
        f"{nome} ({valor:.1f}%) aplicado" if enviado
        else f"bot offline — {nome} não enviado"
    )
    _ui_state["modal_feedback_ate"] = time.time() + 3
    _fechar_modal()


def _scroll_recent(delta: int):
    """Move janela visível do painel RECENT. delta>0 vai pra eventos mais antigos."""
    novo = max(0, _ui_state.get("recent_scroll", 0) + delta)
    _ui_state["recent_scroll"] = novo
    _evento_ui.set()


def _scroll_recent_reset():
    if _ui_state.get("recent_scroll", 0) != 0:
        _ui_state["recent_scroll"] = 0
        _evento_ui.set()


def _ciclar_timeframe():
    """Cicla 10m → 30m → 1h → 1d → 10m."""
    cur = _ui_state.get("timeframe", "10m")
    idx = TIMEFRAMES.index(cur) if cur in TIMEFRAMES else 0
    _ui_state["timeframe"] = TIMEFRAMES[(idx + 1) % len(TIMEFRAMES)]
    _salvar_preferencias()
    _evento_ui.set()


def _ciclar_paleta():
    """Cicla entre as paletas registradas (atalho legacy / fallback)."""
    nomes = list(PALETAS.keys())
    cur = _ui_state.get("paleta", PALETA_DEFAULT)
    idx = nomes.index(cur) if cur in nomes else 0
    proxima = nomes[(idx + 1) % len(nomes)]
    _ui_state["paleta"] = proxima
    aplicar_paleta(proxima)
    _salvar_preferencias()
    _evento_ui.set()


# ── Picker de paleta em modal fullscreen ────────────────────────────────────

def _abrir_picker_paleta():
    """Abre o picker fullscreen com a paleta atual selecionada."""
    nomes = list(PALETAS.keys())
    cur = _ui_state.get("paleta", PALETA_DEFAULT)
    _ui_state["paleta_cursor"]   = nomes.index(cur) if cur in nomes else 0
    _ui_state["paleta_original"] = cur
    _ui_state["fullscreen"]      = "paleta"
    _evento_ui.set()


def _fechar_picker_paleta(aceitar: bool = True):
    """Fecha o picker. Se aceitar=False, volta pra paleta original."""
    if not aceitar:
        orig = _ui_state.get("paleta_original")
        if orig:
            _ui_state["paleta"] = orig
            aplicar_paleta(orig)
    _ui_state["fullscreen"]      = None
    _ui_state["paleta_original"] = None
    _salvar_preferencias()
    _evento_ui.set()


def _navegar_paleta(delta: int):
    """Move cursor no picker e aplica a paleta ao vivo (live preview)."""
    nomes = list(PALETAS.keys())
    cur = _ui_state.get("paleta_cursor", 0)
    novo = (cur + delta) % len(nomes)
    _ui_state["paleta_cursor"] = novo
    nome = nomes[novo]
    _ui_state["paleta"] = nome
    aplicar_paleta(nome)
    _evento_ui.set()


def _selecionar_paleta_por_indice(idx: int):
    """Salto direto pra paleta de índice idx (apenas para teclas 0-9 no picker)."""
    nomes = list(PALETAS.keys())
    if not (0 <= idx < len(nomes)):
        return
    _ui_state["paleta_cursor"] = idx
    nome = nomes[idx]
    _ui_state["paleta"] = nome
    aplicar_paleta(nome)
    _evento_ui.set()


_terminal_old_attrs = None


def _restore_terminal():
    """Restaura modo normal do terminal — chamado em atexit."""
    global _terminal_old_attrs
    if _terminal_old_attrs is not None:
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _terminal_old_attrs)
        except Exception:
            pass


def _keyboard_listener():
    """Thread daemon que escuta atalhos (h/t/c/j/k/g/p/q/Esc/1-4).

    Lê os bytes via os.read() — bypassa o buffering do TextIOWrapper de
    sys.stdin, que pode reter dados mesmo após select() acusar disponibilidade
    (causa típica de "tecla não responde / preciso apertar de novo").

    Garante restauração do terminal mesmo em saída abrupta via atexit.
    """
    import atexit
    global _terminal_old_attrs
    fd = sys.stdin.fileno()
    try:
        _terminal_old_attrs = termios.tcgetattr(fd)
    except termios.error:
        return  # não é tty
    atexit.register(_restore_terminal)

    def _processa(ch: str) -> None:
        # ── Modal de seleção: intercepta primeiro ─────────────────────────────
        if _ui_state.get("modal") == "lucro_pct":
            if ch in ("1", "2", "3", "4"):
                _selecionar_perfil_lucro(int(ch))
                return
            if ch in ("\x1b", "q"):   # ESC ou q cancela
                _fechar_modal()
                return
            return

        # ── Fullscreen do log: scroll + ESC volta ─────────────────────────────
        if _ui_state.get("fullscreen") == "log":
            if ch == "\x1b":            # ESC → sai do fullscreen
                _fechar_fullscreen()
                return
            if ch in ("l",):            # 'l' também alterna (fecha)
                _toggle_fullscreen_log()
                return
            if ch == "j":               # 1 linha pra baixo (mais recente)
                _log_scroll(-1)
                return
            if ch == "k":               # 1 linha pra cima (mais antiga)
                _log_scroll(+1)
                return
            if ch == "d":               # page down (10 linhas)
                _log_scroll(-10)
                return
            if ch == "u":               # page up (10 linhas)
                _log_scroll(+10)
                return
            if ch == "g":               # vai pro fim (mais recente)
                _log_scroll_bottom()
                return
            # 'G' minúsculo já foi pra "g" pelo .lower(); usar 'b' (begin/start)
            if ch == "b":               # vai pro topo (mais antiga)
                _log_scroll_top()
                return
            if ch == "q":               # 'q' fecha apenas o fullscreen
                _fechar_fullscreen()
                return
            return

        # ── Atalhos globais ───────────────────────────────────────────────────
        if ch == "h":
            _toggle_hide()
        elif ch == "t":
            _ciclar_timeframe()
        elif ch == "c":
            _ciclar_paleta()
        elif ch == "j":
            _scroll_recent(+1)
        elif ch == "k":
            _scroll_recent(-1)
        elif ch == "g":
            _scroll_recent_reset()
        elif ch == "p":
            _abrir_modal_lucro()
        elif ch == "l":
            _toggle_fullscreen_log()
        elif ch == "q":
            _restore_terminal()
            os._exit(0)

    try:
        tty.setcbreak(fd)
        while True:
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                continue
            try:
                # Drena TUDO que estiver disponível agora — múltiplas teclas
                # rápidas viram múltiplas chamadas a _processa em sequência,
                # sem precisar esperar o próximo tick de select.
                data = os.read(fd, 64)
            except (BlockingIOError, OSError):
                continue
            if not data:
                continue
            for byte in data:
                ch = chr(byte).lower()
                _processa(ch)
    except Exception:
        pass
    finally:
        _restore_terminal()


# ── Paletas de cores intercambiáveis ─────────────────────────────────────────
# Use tecla 'c' pra ciclar entre elas ao vivo, ou flag --paleta NOME no CLI.
PALETAS: dict[str, dict[str, str]] = {
    # ── Originais ────────────────────────────────────────────────────────────
    "cyber": {       # default — magenta + ciano (sintético neon)
        "MAGENTA":    "#ff00aa",
        "CYAN":       "#00ffcc",
        "GREEN":      "#00ff88",
        "GREEN_DARK": "#1d6e3f",
        "RED":        "#ff3377",
        "AMBER":      "#ffaa00",
        "DIM":        "#5a4a6a",
        "WHITE":      "#f0f0f0",
    },
    "neon-drift": {  # verde dominante + rosa de acento
        "MAGENTA":    "#ff3399",
        "CYAN":       "#00ddaa",
        "GREEN":      "#00ff88",
        "GREEN_DARK": "#108048",
        "RED":        "#ff3399",
        "AMBER":      "#ffcc00",
        "DIM":        "#3d4d3a",
        "WHITE":      "#e8ffe8",
    },
    "matrix": {      # tudo verde, estilo The Matrix
        "MAGENTA":    "#00ff44",
        "CYAN":       "#00aa44",
        "GREEN":      "#00ff44",
        "GREEN_DARK": "#005522",
        "RED":        "#ffff44",   # amarelo pra perdas em vez de vermelho
        "AMBER":      "#aaff44",
        "DIM":        "#003311",
        "WHITE":      "#bbffbb",
    },
    "synthwave": {   # 80s arcade: rosa + roxo + azul
        "MAGENTA":    "#ff00cc",
        "CYAN":       "#00ccff",
        "GREEN":      "#00ff99",
        "GREEN_DARK": "#7a00aa",
        "RED":        "#ff0066",
        "AMBER":      "#ffaa00",
        "DIM":        "#5a3a8a",
        "WHITE":      "#fff0ff",
    },
    "terminal": {    # VT100 vintage: amber + cinza
        "MAGENTA":    "#ffaa00",
        "CYAN":       "#a0a0a0",
        "GREEN":      "#00ff00",
        "GREEN_DARK": "#005500",
        "RED":        "#ff5050",
        "AMBER":      "#ffaa00",
        "DIM":        "#404040",
        "WHITE":      "#e0e0e0",
    },
    "bloomberg": {   # laranja + azul, terminal financeiro clássico
        "MAGENTA":    "#ff7000",
        "CYAN":       "#00aaff",
        "GREEN":      "#00cc88",
        "GREEN_DARK": "#005533",
        "RED":        "#ff4444",
        "AMBER":      "#ffaa00",
        "DIM":        "#666666",
        "WHITE":      "#ffffff",
    },
    "mono": {        # preto e branco, máxima legibilidade em qualquer tela
        "MAGENTA":    "#ffffff",
        "CYAN":       "#cccccc",
        "GREEN":      "#ffffff",
        "GREEN_DARK": "#666666",
        "RED":        "#888888",
        "AMBER":      "#aaaaaa",
        "DIM":        "#555555",
        "WHITE":      "#ffffff",
    },
    # ── Adicionais ───────────────────────────────────────────────────────────
    "bitcoin": {     # tema da casa: laranja BTC + dourado + preto
        "MAGENTA":    "#f7931a",   # Bitcoin orange oficial
        "CYAN":       "#ffcd2c",   # gold
        "GREEN":      "#00d96e",
        "GREEN_DARK": "#5a3508",
        "RED":        "#ff5050",
        "AMBER":      "#ffd700",
        "DIM":        "#4a3320",
        "WHITE":      "#fefcec",
    },
    "dracula": {     # tema clássico — purple/pink/cyan em fundo escuro
        "MAGENTA":    "#ff79c6",
        "CYAN":       "#8be9fd",
        "GREEN":      "#50fa7b",
        "GREEN_DARK": "#266930",
        "RED":        "#ff5555",
        "AMBER":      "#f1fa8c",
        "DIM":        "#6272a4",
        "WHITE":      "#f8f8f2",
    },
    "nord": {        # nórdico frio — azul gélido + roxo discreto
        "MAGENTA":    "#b48ead",
        "CYAN":       "#88c0d0",
        "GREEN":      "#a3be8c",
        "GREEN_DARK": "#3b4252",
        "RED":        "#bf616a",
        "AMBER":      "#ebcb8b",
        "DIM":        "#4c566a",
        "WHITE":      "#eceff4",
    },
    "gruvbox": {     # retrô quente — laranjas/verdes terrosos
        "MAGENTA":    "#d3869b",
        "CYAN":       "#83a598",
        "GREEN":      "#b8bb26",
        "GREEN_DARK": "#3c3836",
        "RED":        "#fb4934",
        "AMBER":      "#fabd2f",
        "DIM":        "#665c54",
        "WHITE":      "#ebdbb2",
    },
    "tokyo-night": {  # noturno moderno — azul/roxo de Tóquio
        "MAGENTA":    "#bb9af7",
        "CYAN":       "#7dcfff",
        "GREEN":      "#9ece6a",
        "GREEN_DARK": "#1f2335",
        "RED":        "#f7768e",
        "AMBER":      "#e0af68",
        "DIM":        "#3b4261",
        "WHITE":      "#c0caf5",
    },
    "monokai": {     # vivido VSCode clássico — pink/cyan/lime
        "MAGENTA":    "#f92672",
        "CYAN":       "#66d9ef",
        "GREEN":      "#a6e22e",
        "GREEN_DARK": "#2d2a1f",
        "RED":        "#f92672",
        "AMBER":      "#e6db74",
        "DIM":        "#75715e",
        "WHITE":      "#f8f8f2",
    },
    "solarized": {   # solarized dark — paleta de Ethan Schoonover
        "MAGENTA":    "#d33682",
        "CYAN":       "#2aa198",
        "GREEN":      "#859900",
        "GREEN_DARK": "#073642",
        "RED":        "#dc322f",
        "AMBER":      "#b58900",
        "DIM":        "#586e75",
        "WHITE":      "#fdf6e3",
    },
    "rose-pine": {   # pastel quente — rosé/foam/iris
        "MAGENTA":    "#c4a7e7",
        "CYAN":       "#9ccfd8",
        "GREEN":      "#31748f",
        "GREEN_DARK": "#26233a",
        "RED":        "#eb6f92",
        "AMBER":      "#f6c177",
        "DIM":        "#6e6a86",
        "WHITE":      "#e0def4",
    },
    "ocean": {       # azul profundo + teal — Sublime Oceanic Next
        "MAGENTA":    "#5ccfe6",
        "CYAN":       "#73d0ff",
        "GREEN":      "#7fdbca",
        "GREEN_DARK": "#1c3848",
        "RED":        "#ff6b6b",
        "AMBER":      "#ffcc66",
        "DIM":        "#465566",
        "WHITE":      "#cbe0f0",
    },
    "lava": {        # quente — vermelho/laranja/dourado
        "MAGENTA":    "#ff4500",
        "CYAN":       "#ffaa00",
        "GREEN":      "#ffd700",
        "GREEN_DARK": "#552200",
        "RED":        "#ff2222",
        "AMBER":      "#ff8800",
        "DIM":        "#661111",
        "WHITE":      "#ffe8d6",
    },
    "forest": {      # terroso — verde folha + marrom
        "MAGENTA":    "#a37a4a",
        "CYAN":       "#7ba87b",
        "GREEN":      "#7cb342",
        "GREEN_DARK": "#1c3220",
        "RED":        "#c25450",
        "AMBER":      "#d4a017",
        "DIM":        "#4a5a3e",
        "WHITE":      "#dde4d4",
    },
    "ice": {         # frio claro — azul gelo + lavanda
        "MAGENTA":    "#a3d8ff",
        "CYAN":       "#d4f1ff",
        "GREEN":      "#a8e6cf",
        "GREEN_DARK": "#2c4a5e",
        "RED":        "#ff9999",
        "AMBER":      "#ffe07d",
        "DIM":        "#5e7a8f",
        "WHITE":      "#f0faff",
    },
}

# Descrições curtas mostradas no picker de paletas (modal fullscreen "c").
PALETAS_DESC: dict[str, str] = {
    "cyber":       "magenta + ciano · synthetic neon (default)",
    "neon-drift":  "verde dominante + rosa de acento",
    "matrix":      "tudo verde · The Matrix",
    "synthwave":   "80s arcade · rosa + roxo + azul",
    "terminal":    "VT100 vintage · âmbar + cinza",
    "bloomberg":   "laranja + azul · terminal financeiro",
    "mono":        "preto e branco · máxima legibilidade",
    "bitcoin":     "laranja BTC + dourado · tema da casa",
    "dracula":     "purple/pink/cyan · clássico dark",
    "nord":        "azul gélido · nórdico frio",
    "gruvbox":     "laranjas terrosos · retrô quente",
    "tokyo-night": "azul/roxo noturno · Tóquio moderno",
    "monokai":     "pink/cyan/lime · VSCode vivido",
    "solarized":   "tons murchos · Solarized dark",
    "rose-pine":   "pastel quente · rosé/foam/iris",
    "ocean":       "azul profundo + teal · Oceanic Next",
    "lava":        "vermelho/laranja · vulcânico",
    "forest":      "verde folha + marrom · terroso",
    "ice":         "azul gelo + lavanda · frio claro",
}

PALETA_DEFAULT = "cyber"

# Globais — começam com a default; reassinados em aplicar_paleta()
MAGENTA    = PALETAS[PALETA_DEFAULT]["MAGENTA"]
CYAN       = PALETAS[PALETA_DEFAULT]["CYAN"]
GREEN      = PALETAS[PALETA_DEFAULT]["GREEN"]
GREEN_DARK = PALETAS[PALETA_DEFAULT]["GREEN_DARK"]
RED        = PALETAS[PALETA_DEFAULT]["RED"]
AMBER      = PALETAS[PALETA_DEFAULT]["AMBER"]
DIM        = PALETAS[PALETA_DEFAULT]["DIM"]
WHITE      = PALETAS[PALETA_DEFAULT]["WHITE"]


def aplicar_paleta(nome: str):
    """Reassina as globais de cor pra paleta escolhida."""
    global MAGENTA, CYAN, GREEN, GREEN_DARK, RED, AMBER, DIM, WHITE
    p = PALETAS.get(nome) or PALETAS[PALETA_DEFAULT]
    MAGENTA    = p["MAGENTA"]
    CYAN       = p["CYAN"]
    GREEN      = p["GREEN"]
    GREEN_DARK = p["GREEN_DARK"]
    RED        = p["RED"]
    AMBER      = p["AMBER"]
    DIM        = p["DIM"]
    WHITE      = p["WHITE"]

console = Console()


# ── Helpers ──────────────────────────────────────────────────────────────────

BLOCKS = "▁▂▃▄▅▆▇█"

def sparkline(values: list[float], width: int = 40) -> str:
    if not values:
        return "—" * width
    vs = values[-width:]
    lo, hi = min(vs), max(vs)
    rng = hi - lo or 1
    return "".join(BLOCKS[min(7, int((v - lo) / rng * 7))] for v in vs)


def colored_sparkline(values: list[float], width: int = 40,
                      color_up=None, color_down=None) -> Text:
    """Sparkline com cor verde/vermelho conforme última direção."""
    color_up   = color_up   or GREEN
    color_down = color_down or RED
    if not values or len(values) < 2:
        return Text("—" * width, style=DIM)
    direcao = color_up if values[-1] >= values[0] else color_down
    return Text(sparkline(values, width), style=direcao)


def chart_vertical(values: list[float], width: int = 60, height: int = 6,
                   cor_up: Optional[str] = None, cor_down: Optional[str] = None) -> Text:
    # Resolve cores no momento da chamada (responde ao tema atual)
    cor_up   = cor_up   or GREEN
    cor_down = cor_down or GREEN_DARK
    """
    Plot ASCII vertical multi-linha, com cor por direção:
      • Coluna em cor_up (default verde claro)   se o valor subiu vs. anterior
      • Coluna em cor_down (default verde escuro) se caiu
    Cada coluna usa 'height' linhas e (width // n_velas) chars de largura,
    expandindo cada vela pra preencher a largura quando há poucos pontos.
    """
    if not values or len(values) < 2:
        return Text("\n".join([" " * width] * height), style=DIM)

    n = len(values)
    if n > width:
        vs = values[-width:]
        n = width
    else:
        vs = list(values)

    # Distribui 'width' chars entre n velas (algumas ficam 1 char mais largas)
    # pra preencher o painel inteiro, sem sobra à direita.
    base   = width // n
    extras = width % n
    # Espalha os extras uniformemente, em vez de concentrar no início:
    # vela i ganha +1 char se floor((i+1)*extras/n) > floor(i*extras/n).
    larguras_col = []
    acumulado_anterior = 0
    for i in range(n):
        acumulado_atual = ((i + 1) * extras) // n
        larguras_col.append(base + (acumulado_atual - acumulado_anterior))
        acumulado_anterior = acumulado_atual

    lo, hi = min(vs), max(vs)
    rng = hi - lo or 1
    H = height * 8

    alturas = [(v - lo) / rng * H for v in vs]
    direcoes = ["up"]
    for i in range(1, len(vs)):
        direcoes.append("up" if vs[i] >= vs[i - 1] else "down")

    NIVEIS = " ▁▂▃▄▅▆▇"
    out = Text()
    for linha_idx in range(height - 1, -1, -1):
        base_lvl = linha_idx * 8
        for col_idx, h in enumerate(alturas):
            nivel = h - base_lvl
            if nivel >= 8:
                ch = "█"
            elif nivel > 0:
                ch = NIVEIS[int(nivel)]
            else:
                ch = " "
            cor = cor_up if direcoes[col_idx] == "up" else cor_down
            out.append(ch * larguras_col[col_idx], style=f"bold {cor}")
        out.append("\n")
    return out


def fmt_brl(v: float, prec: int = 2) -> str:
    return f"R$ {v:,.{prec}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def fmt_btc(v: float) -> str:
    return f"₿ {v:.8f}"


def fmt_pct(v: float, color: bool = True) -> Text:
    s = f"{v:+.2f}%"
    if not color:
        return Text(s)
    return Text(s, style=GREEN if v > 0 else RED if v < 0 else WHITE)


# ── Big text (ASCII art para saldo/lucro destacados) ─────────────────────────

# Fontes compactas (3 linhas) — legíveis e elegantes
# 'future': box drawing unicode (limpo, cyber). 'mini': fallback em telas estreitas.
FONT_CHAR_WIDTH = {"future": 3, "mini": 4}
_figlets: dict[str, Figlet] = {}


def _get_figlet(font: str) -> Figlet:
    if font not in _figlets:
        _figlets[font] = Figlet(font=font)
    return _figlets[font]


def _escolher_fonte(texto: str, largura: int) -> str:
    """Escolhe a fonte mais legível que cabe em 'largura' chars."""
    for font in ("future", "mini"):
        if len(texto) * FONT_CHAR_WIDTH[font] <= largura:
            return font
    return "mini"


def big_text(s: str, largura: int, color: str) -> Text:
    """Renderiza string como ASCII art colorido, com fonte compacta."""
    font = _escolher_fonte(s, largura)
    out = _get_figlet(font).renderText(s).rstrip("\n")
    return Text(out, style=f"bold {color}")


# ── Larguras responsivas dos painéis ─────────────────────────────────────────
# Painel = (largura_console × ratio_horizontal/soma_ratios_da_row) − overhead
# overhead = 2 (bordas) + 2 (padding lateral) ≈ 4

def calcular_larguras(console: Console) -> dict[str, int]:
    w = console.size.width
    half = max(30, int(w / 2) - 4)
    # row1 ratios: chart=5, orderbook=2, streak=3 (total=10)
    s1 = 5 + 2 + 3
    # row2 ratios: analytics=3, signal=3, recent=5 (total=11)
    s2 = 3 + 3 + 5
    return {
        "wallet":    max(80, w - 4),
        "blocos":    max(80, w - 4),    # full-width
        "log":       max(80, w - 4),    # full-width
        "chart":     max(30, int(w * 5 / s1) - 4),
        "orderbook": max(20, int(w * 2 / s1) - 4),
        "streak":    max(20, int(w * 3 / s1) - 4),
        "analytics": max(25, int(w * 3 / s2) - 4),
        "signal":    max(25, int(w * 3 / s2) - 4),
        "recent":    max(30, int(w * 5 / s2) - 4),
        "cotas":     half,
    }


# ── Header ────────────────────────────────────────────────────────────────────

def render_header(ctx: dict) -> Panel:
    # Preço em TEMPO REAL: sempre lê o último ticker do WS do bot (push ~1s da
    # Binance). Só cai pro ctx (atualizado a cada `args.rate`) se o WS não tiver
    # snapshot fresco. O resto dos campos (saldo, trades, wr) é "5s delay".
    preco = 0.0
    if _bot_ws is not None:
        t_ws = _bot_ws.get("ticker")
        if t_ws:
            try:
                preco = float(t_ws.get("last_price", 0))
            except (TypeError, ValueError):
                preco = 0.0
    if preco <= 0:
        preco = ctx.get("preco", 0.0)

    saldo  = ctx.get("saldo_total", 0.0)
    trades = ctx.get("total_trades", 0)
    vendas = ctx.get("total_vendas", 0)
    wr     = ctx.get("win_rate", 0.0)
    agora  = datetime.now().strftime("%H:%M:%S")
    modo   = "REAL" if not config.MODO_SIMULACAO else "SIM"

    left = Text()
    left.append(" ₿ ",                 style=f"bold {MAGENTA}")
    left.append("CRIPTOBOT v2 ",        style=f"bold {WHITE}")
    left.append("· ",                   style=DIM)
    left.append(f"{config.PAR} ",       style=CYAN)
    left.append("· ",                   style=DIM)
    left.append(f"{config.EXCHANGE.upper()} ", style=AMBER)
    left.append("· ",                   style=DIM)
    left.append(f"{modo} ",             style=f"bold {GREEN if modo == 'SIM' else RED}")

    saldo_str = "R$ ●●●●" if _ui_state["ocultar"] else fmt_brl(saldo)

    right = Text()
    right.append("BTC ",        style=DIM)
    right.append(fmt_brl(preco, 0), style=f"bold {WHITE}")
    right.append("   SALDO ",   style=DIM)
    right.append(saldo_str, style=f"bold {CYAN}")
    right.append("   TRADES ",  style=DIM)
    right.append(f"{vendas}/{trades} ", style=WHITE)
    right.append("WR ",         style=DIM)
    right.append(f"{wr:.0f}%",  style=GREEN if wr >= 50 else RED)
    right.append(f"   {agora}", style=AMBER)

    grid = Table.grid(expand=True)
    grid.add_column(justify="left", ratio=1)
    grid.add_column(justify="right", ratio=1)
    grid.add_row(left, right)
    return Panel(grid, border_style=MAGENTA, box=box.HEAVY, padding=(0, 1))


# ── Painel WALLET ─────────────────────────────────────────────────────────────

def render_wallet(ctx: dict) -> Panel:
    """
    Painel com SALDO, LUCRO e BTC destacados em fonte big.
    Tecla 'h' alterna ocultar (tarja sólida sobre os valores).
    """
    saldo    = ctx.get("saldo_total", 0.0)
    brl      = ctx.get("brl", 0.0)          # dinheiro livre na corretora
    btc      = ctx.get("btc", 0.0)
    lucro    = ctx.get("lucro_realizado", 0.0)
    bh_pct   = ctx.get("retorno_pct", 0.0)
    deposito = ctx.get("total_deposito", 0.0)
    saque    = ctx.get("total_saque", 0.0)
    trades   = ctx.get("total_compras", 0)
    vendas   = ctx.get("total_vendas", 0)
    win_rate = ctx.get("win_rate", 0.0)
    pf       = ctx.get("profit_factor", 0.0)
    largura  = ctx.get("widths", {}).get("wallet", 50)

    oculto = _ui_state["ocultar"]
    if oculto:
        saldo_str = lucro_str = btc_str = brl_str = deposito_str = ""
        ret_str   = "●●●%"
        cor_lucro = AMBER
    else:
        saldo_str = f"R$ {saldo:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        brl_str   = f"R$ {brl:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        sinal = "+" if lucro >= 0 else "-"
        lucro_str = f"{sinal}R$ {abs(lucro):,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        btc_str   = f"{btc:.8f}"   # ex: 0.00024670
        deposito_str = f"R$ {deposito:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
        ret_str   = f"{bh_pct:+.2f}%"
        cor_lucro = GREEN if lucro > 0 else RED if lucro < 0 else AMBER

    def tarja(cor: str, n_linhas: int = 3) -> Text:
        bar = "█" * largura
        return Text("\n".join([bar] * n_linhas), style=f"bold {cor}")

    # Cabeçalho
    cab = Text()
    cab.append("◆ SALDO   ", style=DIM)
    cab.append(f"{modo_str()} ", style=GREEN if config.MODO_SIMULACAO else f"bold {RED}")
    cab.append(f" · {trades} compras · {vendas} vendas", style=DIM)

    # Largura disponível por célula (5 colunas) — descontando padding entre elas
    largura_celula = max(16, (largura - 10) // 5)

    def col(label_text: Text, big: Text) -> Group:
        return Group(label_text, big)

    # ── Cor do SALDO TOTAL conforme P&L real vs TOTAL DEPÓSITO ─────────────
    # Patrimônio realizado total = saldo atual + total já sacado.
    # P&L real = (saldo + saque) − depósito.
    #   maior  → verde (lucrando, mesmo que pouco)
    #   igual  → âmbar (break-even, ±0.05% pra tolerância de float)
    #   menor  → vermelho (perdendo, mesmo que pouco)
    # Sem depósito conhecido → ciano (neutro)
    patrimonio_total = saldo + saque
    if deposito > 0:
        diff_brl_saldo = patrimonio_total - deposito
        diff_pct_saldo = diff_brl_saldo / deposito * 100
        # Tolerância mínima pra absorver ruído de tick do BTC (centavos),
        # caso contrário a cor pulsaria entre verde/vermelho a cada update.
        if abs(diff_brl_saldo) < 0.01:
            cor_saldo = AMBER
        elif diff_pct_saldo > 0:
            cor_saldo = GREEN
        else:
            cor_saldo = RED
    else:
        cor_saldo = CYAN
        diff_pct_saldo = 0.0

    # Labels de cada coluna
    lbl_deposito = Text()
    lbl_deposito.append("◆ TOTAL DEPÓSITO", style=DIM)
    if saque > 0 and not oculto:
        lbl_deposito.append(f"\n  saque −R${saque:,.2f}".replace(",", "_").replace(".", ",").replace("_", "."), style=DIM)

    lbl_saldo = Text()
    lbl_saldo.append("◆ SALDO TOTAL", style=DIM)
    if deposito > 0 and not oculto:
        lbl_saldo.append(f"  {diff_pct_saldo:+.2f}%", style=cor_saldo)

    lbl_brl = Text()
    lbl_brl.append("◆ BRL LIVRE ", style=DIM)
    lbl_brl.append("(corretora)", style=DIM)

    lbl_btc = Text()
    lbl_btc.append("◆ BTC TOTAL", style=DIM)

    lbl_lucro = Text()
    lbl_lucro.append("◆ LUCRO  ", style=DIM)
    lbl_lucro.append(ret_str, style=cor_lucro)

    # Big texts (ou tarja em modo oculto). TOTAL DEPÓSITO em magenta (capital
    # injetado), SALDO TOTAL muda de cor conforme P&L vs depósito.
    deposito_big = tarja(MAGENTA)   if oculto else big_text(deposito_str, largura_celula, MAGENTA)
    saldo_big    = tarja(cor_saldo) if oculto else big_text(saldo_str,    largura_celula, cor_saldo)
    brl_big   = tarja(GREEN)      if oculto else big_text(brl_str,   largura_celula, GREEN)
    btc_big   = tarja(AMBER)      if oculto else big_text(btc_str,   largura_celula, AMBER)
    lucro_big = tarja(cor_lucro)  if oculto else big_text(lucro_str, largura_celula, cor_lucro)

    # Grid horizontal — 5 colunas, uma por valor
    grid = Table.grid(expand=True, padding=(0, 1))
    for _ in range(5):
        grid.add_column(ratio=1)
    grid.add_row(
        col(lbl_deposito, deposito_big),
        col(lbl_saldo,    saldo_big),
        col(lbl_brl,      brl_big),
        col(lbl_btc,      btc_big),
        col(lbl_lucro,    lucro_big),
    )

    # Cabeçalho compacto + footer
    cab = Text()
    cab.append("◆ ", style=DIM)
    cab.append(f"{modo_str()} ", style=GREEN if config.MODO_SIMULACAO else f"bold {RED}")
    cab.append(f" · {trades} compras · {vendas} vendas  ", style=DIM)
    cab.append(f"·  WIN-RATE ", style=DIM)
    cab.append(f"{win_rate:.0f}%",
               style=GREEN if win_rate >= 50 else RED if vendas else DIM)
    cab.append("  ·  PF ", style=DIM)
    cab.append(f"{pf:.2f}" if pf else "—",
               style=GREEN if pf >= 1.3 else RED if pf else DIM)

    return Panel(
        Group(cab, grid),
        title="[bold]◆ WALLET[/]",
        border_style=MAGENTA, box=box.HEAVY, padding=(0, 1),
    )


def modo_str():
    return "LIVE" if not config.MODO_SIMULACAO else "SIM"


# ── Painel CHART ──────────────────────────────────────────────────────────────

def render_chart(ctx: dict) -> Panel:
    candles = ctx.get("candles_chart") or []
    largura = ctx.get("widths", {}).get("chart", 58)
    altura  = ctx.get("chart_altura", 6)
    closes  = [float(c[4]) for c in candles]
    preco   = ctx.get("preco", 0.0)
    tf      = ctx.get("timeframe", "10m")
    tf_titulo = ctx.get("timeframe_titulo", "")

    if not closes:
        return Panel(Text("sem dados", style=DIM),
                     title=f"[bold]◆ {config.PAR} · {tf_titulo}[/]",
                     border_style=DIM, box=box.HEAVY)

    chg_pct = (closes[-1] - closes[0]) / closes[0] * 100
    hi, lo  = max(closes), min(closes)

    head = Text()
    head.append(f"{fmt_brl(preco, 0)}  ", style=f"bold {WHITE}")
    head.append_text(fmt_pct(chg_pct))
    head.append(f"   HI {fmt_brl(hi, 0)}  LO {fmt_brl(lo, 0)}", style=DIM)

    grafico = chart_vertical(closes, width=largura, height=altura)

    lab_lo = fmt_brl(lo, 0)
    lab_hi = fmt_brl(hi, 0)
    espaco = max(1, largura - len(lab_lo) - len(lab_hi))
    footer = Text(f"{lab_lo}{' ' * espaco}{lab_hi}", style=DIM)

    return Panel(
        Group(head, Text(""), grafico, footer),
        title=f"[bold]◆ {config.PAR} · {tf_titulo} · {len(closes)} velas[/]",
        border_style=CYAN, box=box.HEAVY, padding=(0, 1),
    )


# ── Painel BLOCOS MINERADOS · representação visual das compras abertas ───────

# Tamanhos de bloco em ordem decrescente de espaço.
# (largura, altura, separação_h, separação_v)
TAMANHOS_BLOCO = [
    (9, 4, 1, 1),   # full info: R$ X + P&L%
    (7, 3, 1, 0),   # médio: só P&L%
    (5, 3, 1, 0),   # compacto: P&L% reduzido
    (4, 2, 0, 0),   # mini: só cor (com mini texto)
    (3, 2, 0, 0),   # micro: 3x2 bloco cheio colorido
    (2, 1, 0, 0),   # nano: dois chars
    (1, 1, 0, 0),   # pixel: 1 char por compra
]


def _cor_pnl(pnl_pct: float) -> str:
    """Cor por sinal do PnL: negativo → vermelho, positivo → verde, zero → âmbar.
    Sem deadzone — qualquer queda, por mínima que seja, fica vermelha.
    """
    if pnl_pct > 0:
        return GREEN
    if pnl_pct < 0:
        return RED
    return AMBER


def _bloco_compra(compra: dict, preco_atual: float, w: int, h: int) -> list[Text]:
    """
    Renderiza bloco da compra no tamanho especificado.
    Tamanhos suportados (w × h): 9×4, 7×3, 5×3, 4×2, 3×2, 2×1, 1×1.
    """
    preco_compra = compra.get("preco_unitario", 0) or 0
    brl_gasto    = compra.get("brl_gasto", 0) or 0
    pnl_pct = ((preco_atual - preco_compra) / preco_compra * 100) if preco_compra else 0
    cor = _cor_pnl(pnl_pct)
    estilo = f"bold {cor}"

    if w == 9 and h == 4:
        # Full info — SEMPRE com fração (1 decimal) quando cabe.
        # Bucket por valor JÁ ARREDONDADO pra evitar overflow tipo 999.99 → "1000."
        if brl_gasto >= 9999.5:
            brl_repr = f"R${brl_gasto/1000:.1f}k"
        elif brl_gasto >= 999.95:
            brl_repr = f"R${brl_gasto:>5.0f}"        # R$ 1234
        elif brl_gasto >= 99.95:
            brl_repr = f"R${brl_gasto:>5.1f}"        # R$ 123.4
        elif brl_gasto >= 9.995:
            brl_repr = f"R$ {brl_gasto:>4.1f}"       # R$ 55.0
        else:
            brl_repr = f"R$ {brl_gasto:>4.2f}"       # R$ 8.50
        interior = 7
        return [
            Text("┏" + "━" * interior + "┓", style=estilo),
            Text("┃" + brl_repr.center(interior)[:interior] + "┃", style=estilo),
            Text("┃" + f"{pnl_pct:+.1f}%".center(interior) + "┃", style=estilo),
            Text("┗" + "━" * interior + "┛", style=estilo),
        ]

    # Formata BRL pra caber no espaço (com fração quando o espaço permite)
    def fmt_brl_compacto(v: float, n_chars: int) -> str:
        if n_chars >= 5:
            # cabe decimal mesmo em valores grandes
            if v >= 10000:
                s = f"{v/1000:.1f}k"   # 10.0k
            elif v >= 1000:
                s = f"{v:.0f}"          # 1234
            elif v >= 100:
                s = f"{v:.1f}"          # 123.4
            else:
                s = f"{v:.2f}"          # 55.00 / 8.50
        elif n_chars >= 4:
            if v >= 1000:
                s = f"{v/1000:.1f}k"
            elif v >= 100:
                s = f"{v:.0f}"
            elif v >= 10:
                s = f"{v:.1f}"          # 55.0
            else:
                s = f"{v:.2f}"          # 8.50
        elif n_chars == 3:
            if v >= 1000:
                s = f"{v/1000:.0f}k"
            elif v >= 10:
                s = f"{v:.0f}"          # 55
            else:
                s = f"{v:.1f}"          # 5.0
        else:
            s = f"{v:.0f}" if v >= 1 else f"{v:.1f}"
        return s.center(n_chars)[:n_chars]

    if w == 7 and h == 3:
        # médio: borda topo + P&L + borda baixo (compacto, sem valor BRL)
        interior = 5
        return [
            Text("┏" + "━" * interior + "┓", style=estilo),
            Text("┃" + f"{pnl_pct:+.1f}%".center(interior) + "┃", style=estilo),
            Text("┗" + "━" * interior + "┛", style=estilo),
        ]

    if w == 5 and h == 3:
        # compacto: valor abreviado
        interior = 3
        brl_line = fmt_brl_compacto(brl_gasto, interior)
        return [
            Text("┏" + "━" * interior + "┓", style=estilo),
            Text("┃" + brl_line + "┃", style=estilo),
            Text("┗" + "━" * interior + "┛", style=estilo),
        ]

    if w == 4 and h == 2:
        # mini: 4 chars de borda + valor enxuto
        brl_line = fmt_brl_compacto(brl_gasto, 4)
        return [
            Text("▟██▙", style=estilo),
            Text(brl_line[:4], style=estilo),
        ]

    if w == 3 and h == 2:
        # micro: 3 chars (valor abreviado)
        brl_line = fmt_brl_compacto(brl_gasto, 3)
        return [
            Text("███", style=estilo),
            Text(brl_line, style=estilo),
        ]

    if w == 2 and h == 1:
        return [Text("██", style=estilo)]

    # 1 × 1: um char por cota
    return [Text("█", style=estilo)]


def render_blocos_compras(ctx: dict) -> Panel:
    """
    Renderiza as compras abertas como blocos de bitcoin "minerados".
    Compra recém-vendida (após uma venda) some do painel automaticamente —
    db.compras_abertas() já filtra pelas que estão DESDE a última venda.
    """
    # Usa tabela `blocos` (FIFO compra→venda) — mostra apenas os blocos AINDA ABERTOS.
    # Quando uma venda fecha um bloco, ele some daqui automaticamente.
    try:
        blocos_raw = db.blocos_abertos()
    except Exception:
        blocos_raw = []
    # Adapta formato pro renderer (espera as chaves de compra)
    compras = [{
        "id":             b["id"],
        "timestamp":      b.get("aberto_em", ""),
        "preco_unitario": b["preco_compra"],
        "brl_gasto":      b["brl_gasto"],
        "btc_recebido":   b["btc"],
    } for b in blocos_raw]

    largura_painel = ctx.get("widths", {}).get("blocos", 80)
    altura_painel  = ctx.get("blocos_altura", 11)
    preco_atual    = ctx.get("preco", 0.0)
    util_h         = altura_painel - 2

    title_base = "[bold]◆ BLOCOS · ₿ MINERADOS"

    if not compras:
        return Panel(
            Text("\n  Nenhum bloco minerado.\n  Cada compra aparece aqui como um bloco.\n",
                 style=DIM),
            title=f"{title_base} · 0[/]",
            border_style=AMBER, box=box.HEAVY, padding=(0, 1),
        )

    n = len(compras)

    # Procura o MAIOR tamanho de bloco que cabe TODAS as compras.
    bloco_w = bloco_h = sep_w = sep_v = None
    for (w, h, sw, sv) in TAMANHOS_BLOCO:
        cols = max(1, (largura_painel + sw) // (w + sw))
        linhas_blocos = max(1, (util_h + sv) // (h + sv))
        cap = cols * linhas_blocos
        if cap >= n:
            bloco_w, bloco_h, sep_w, sep_v = w, h, sw, sv
            break
    if bloco_w is None:
        # Capacidade < n mesmo no menor tamanho — usa o menor mas mostra recortado
        bloco_w, bloco_h, sep_w, sep_v = TAMANHOS_BLOCO[-1]
        cols = max(1, (largura_painel + sep_w) // (bloco_w + sep_w))
        linhas_blocos = max(1, (util_h + sep_v) // (bloco_h + sep_v))

    max_blocos    = cols * linhas_blocos
    compras_visiveis = compras[-max_blocos:]
    ocultas          = len(compras) - len(compras_visiveis)

    titulo_suffix = f"{n}"
    if ocultas > 0:
        titulo_suffix += f"  ({ocultas} ocultos)"
    titulo_suffix += f"  ·  {bloco_w}×{bloco_h}"

    saida = Text()
    for chunk_start in range(0, len(compras_visiveis), cols):
        chunk = compras_visiveis[chunk_start:chunk_start + cols]
        linhas_dos_blocos = [_bloco_compra(c, preco_atual, bloco_w, bloco_h) for c in chunk]
        for line_idx in range(bloco_h):
            for bi, bloco in enumerate(linhas_dos_blocos):
                saida.append_text(bloco[line_idx])
                if bi < len(linhas_dos_blocos) - 1 and sep_w:
                    saida.append(" " * sep_w)
            saida.append("\n")
        if sep_v:
            saida.append("\n")

    return Panel(
        saida,
        title=f"{title_base} · {titulo_suffix}[/]",
        border_style=AMBER, box=box.HEAVY, padding=(0, 1),
    )


# ── Painel ORDER BOOK ────────────────────────────────────────────────────────

def render_orderbook(ctx: dict) -> Panel:
    book = ctx.get("orderbook")
    if not book or "asks" not in book or "bids" not in book:
        return Panel(Text("sem dados", style=DIM), title="[bold]◆ ORDER BOOK[/]",
                     border_style=DIM, box=box.HEAVY)

    tbl = Table(expand=True, box=None, show_header=False, padding=(0, 1))
    tbl.add_column(justify="right")
    tbl.add_column(justify="right")

    # Asks de cima pra baixo (mais alto primeiro)
    for p, q in reversed(book["asks"][:3]):
        tbl.add_row(Text(fmt_brl(p, 0), style=RED), Text(f"{q:.4f}", style=DIM))
    spread_brl = book["asks"][0][0] - book["bids"][0][0]
    spread_pct = spread_brl / book["bids"][0][0] * 100
    tbl.add_row(Text(f"  spread {spread_pct:.4f}% (R${spread_brl:.0f})", style=f"bold {AMBER}"), Text(""))
    for p, q in book["bids"][:3]:
        tbl.add_row(Text(fmt_brl(p, 0), style=GREEN), Text(f"{q:.4f}", style=DIM))

    return Panel(tbl, title="[bold]◆ ORDER BOOK[/]", border_style=MAGENTA,
                 box=box.HEAVY, padding=(0,1))


# ── Painel STREAK ────────────────────────────────────────────────────────────

def render_streak(ctx: dict) -> Panel:
    streak     = ctx.get("streak_atual", 0)
    streak_tipo = ctx.get("streak_tipo", "")
    melhor     = ctx.get("melhor_trade", 0.0)
    pior       = ctx.get("pior_trade", 0.0)
    sinal      = ctx.get("sinal")
    equity     = ctx.get("equity_curve", [])

    cor = GREEN if streak_tipo == "WIN" else RED if streak_tipo == "LOSS" else DIM
    largura = ctx.get("widths", {}).get("streak", 58)

    txt = Text()
    if streak_tipo:
        txt.append(f"x {streak} ", style=f"bold {cor} on default")
        txt.append(f"+{streak} {streak_tipo}\n", style=cor)
    else:
        txt.append("sem trades ainda\n", style=DIM)

    spark = colored_sparkline(equity, width=largura) if equity else Text("—" * largura, style=DIM)
    txt.append(spark)

    # Grid 4 colunas — label/valor lado a lado pra economizar altura.
    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(style=DIM); grid.add_column(justify="right")
    grid.add_column(style=DIM); grid.add_column(justify="right")
    grid.add_row(
        "MELHOR", Text(fmt_brl(melhor) if melhor else "—",
                       style=GREEN if melhor > 0 else DIM),
        "PIOR",   Text(fmt_brl(pior) if pior else "—",
                       style=RED if pior < 0 else DIM),
    )
    if sinal:
        grid.add_row(
            "AÇÃO",   Text(sinal.acao, style=cor_acao(sinal.acao)),
            "REGIME", Text(sinal.regime.replace("TENDENCIA_", ""),
                           style=cor_regime(sinal.regime)),
        )

    return Panel(Group(txt, grid), title="[bold]◆ STREAK / PERFORMANCE[/]",
                 border_style=MAGENTA, box=box.HEAVY, padding=(0, 1))


def cor_acao(acao: str) -> str:
    return {"COMPRAR": GREEN, "VENDER": RED, "AGUARDAR": AMBER}.get(acao, WHITE)


def cor_regime(reg: str) -> str:
    return {"TENDENCIA_ALTA": GREEN, "TENDENCIA_BAIXA": RED, "LATERAL": AMBER}.get(reg, WHITE)


# ── Painel INDICATORS ────────────────────────────────────────────────────────

def render_indicators(ctx: dict) -> Panel:
    sinal = ctx.get("sinal")
    if not sinal:
        return Panel(Text("calculando indicadores…", style=DIM),
                     title="[bold]◆ SIGNAL MAP[/]", border_style=DIM, box=box.HEAVY)

    tbl = Table(expand=True, box=None, show_header=False, padding=(0, 1))
    tbl.add_column(justify="left", style=DIM, ratio=1)
    tbl.add_column(justify="left", ratio=2)

    rsi_bar = rsi_visual(sinal.rsi)
    atr_pct = sinal.atr / sinal.preco * 100
    adx_bar = adx_visual(sinal.adx)

    tbl.add_row("RSI",      rsi_bar)
    tbl.add_row("ADX",      adx_bar)
    tbl.add_row("BB",       Text(sinal.preco_vs_bb, style=cor_bb(sinal.preco_vs_bb)))
    tbl.add_row("MACD",     Text(sinal.macd_momentum, style=cor_macd(sinal.macd_momentum)))
    tbl.add_row("EMA9/21",  Text(sinal.tendencia_ema,
                                  style=cor_regime(f"TENDENCIA_{sinal.tendencia_ema}")
                                  if sinal.tendencia_ema != "LATERAL" else AMBER))
    tbl.add_row("ATR%",     Text(f"{atr_pct:.2f}%", style=AMBER))
    tbl.add_row("MACRO 4h", Text(sinal.tendencia_macro,
                                  style=GREEN if sinal.tendencia_macro == "ALTA" else RED))
    tbl.add_row("REGIME",   Text(sinal.regime.replace("TENDENCIA_", ""),
                                  style=cor_regime(sinal.regime)))

    scores = Text()
    scores.append("\nScore COMPRA ", style=DIM)
    scores.append(f"{sinal.score_compra} ", style=f"bold {GREEN}")
    scores.append(f"(min {config.SCORE_COMPRA_MIN})   ", style=DIM)
    scores.append("Score VENDA ", style=DIM)
    scores.append(f"{sinal.score_venda} ", style=f"bold {RED}")
    scores.append(f"(min {config.SCORE_VENDA_MIN})   ", style=DIM)
    scores.append("→ ", style=DIM)
    scores.append(sinal.acao, style=f"bold {cor_acao(sinal.acao)}")

    return Panel(Group(tbl, scores), title="[bold]◆ SIGNAL MAP[/]",
                 border_style=CYAN, box=box.HEAVY, padding=(0,1))


def rsi_visual(rsi: float) -> Text:
    bar_len = 20
    filled = int(rsi / 100 * bar_len)
    color = RED if rsi > 70 else GREEN if rsi < 30 else AMBER
    bar = "█" * filled + "░" * (bar_len - filled)
    t = Text()
    t.append(f"{rsi:5.1f} ", style=f"bold {color}")
    t.append(bar, style=color)
    return t


def adx_visual(adx: float) -> Text:
    bar_len = 20
    filled = min(bar_len, int(adx / 50 * bar_len))
    color = MAGENTA if adx > 25 else AMBER if adx > 15 else DIM
    bar = "█" * filled + "░" * (bar_len - filled)
    t = Text()
    t.append(f"{adx:5.1f} ", style=f"bold {color}")
    t.append(bar, style=color)
    return t


def cor_bb(s: str) -> str:
    return {"ABAIXO": GREEN, "ACIMA": RED, "DENTRO": AMBER}.get(s, WHITE)


def cor_macd(s: str) -> str:
    return {"BULLISH": GREEN, "BEARISH": RED, "NEUTRO": AMBER}.get(s, WHITE)


# ── Painel RECENT TRADES ─────────────────────────────────────────────────────

def render_recent(ctx: dict) -> Panel:
    """
    Mostra histórico recente combinando:
      • Ordens LIMIT ainda abertas na exchange  → status PENDENTE
      • Compras efetivadas (BTC na carteira)    → status OPEN
      • Vendas executadas                       → status WIN / LOSS
    """
    try:
        pendentes = db.listar_ordens_pendentes()
    except Exception:
        pendentes = []
    # Busca um histórico maior — habilita scroll real no painel.
    compras = db.ultimas_compras(50)
    vendas  = db.ultimas_vendas(50)

    eventos = []  # tuples (ts, tipo, preco, brl, pnl_pct, status, cor_status)

    # 1) Ordens ainda no orderbook (LIMIT não preenchidas)
    for p in pendentes:
        st = p["status"]  # NEW | PARTIALLY_FILLED | ...
        rotulo = "PARCIAL" if st == "PARTIALLY_FILLED" else "PENDENTE"
        eventos.append((
            p["criada_em"], p["lado"], p["preco"], p["quantidade_quote"],
            None, rotulo, AMBER,
        ))

    # 2) Compras efetivadas (BTC já na carteira — POSIÇÃO aberta)
    agora = datetime.now()
    for c in compras:
        try:
            ts_c = datetime.fromisoformat(c["timestamp"])
            idade = (agora - ts_c).total_seconds()
            if idade < 60:
                rotulo = f"POS {int(idade)}s"
            elif idade < 3600:
                rotulo = f"POS {int(idade/60)}m"
            elif idade < 86400:
                rotulo = f"POS {int(idade/3600)}h"
            else:
                rotulo = f"POS {int(idade/86400)}d"
        except Exception:
            rotulo = "POSIÇÃO"
        eventos.append((
            c["timestamp"], "BUY", c["preco_unitario"], c["brl_gasto"],
            None, rotulo, CYAN,
        ))

    # 3) Vendas
    for v in vendas:
        win = v["lucro_brl"] > 0
        pnl_pct = (v["lucro_brl"] / v["brl_recebido"] * 100) if v["brl_recebido"] else 0
        eventos.append((
            v["timestamp"], "SELL", v["preco_unitario"], v["brl_recebido"],
            pnl_pct, "WIN" if win else "LOSS", GREEN if win else RED,
        ))

    eventos.sort(key=lambda e: e[0], reverse=True)

    if not eventos:
        _ui_state["recent_scroll"] = 0
        return Panel(Text("\n   sem operações no banco ainda\n", style=DIM),
                     title="[bold]◆ RECENT[/]", border_style=MAGENTA, box=box.HEAVY)

    # ── Scroll window ────────────────────────────────────────────────────────
    # row2 mede 11 → painel = 11 linhas; borda(2) + cabeçalho(1) = 3 → 8 visíveis.
    # Mantemos 7 visíveis pra dar uma folga e caber o indicador "▲ MORE".
    VISIVEIS = 7
    total = len(eventos)
    max_off = max(0, total - VISIVEIS)
    off = max(0, min(_ui_state.get("recent_scroll", 0), max_off))
    _ui_state["recent_scroll"] = off  # clamp persistido
    janela = eventos[off:off + VISIVEIS]

    tbl = Table(expand=True, box=None, show_header=True, header_style=DIM, padding=(0, 1))
    tbl.add_column("TIME",   style=DIM, width=8)
    tbl.add_column("OP",     width=4)
    tbl.add_column("PRECO",  justify="right")
    tbl.add_column("BRL",    justify="right")
    tbl.add_column("PnL",    justify="right")
    tbl.add_column("STATUS", justify="right")

    for ts, tipo, preco, brl, pnl_pct, status, cor_status in janela:
        h = ts.split("T")[1][:8] if "T" in ts else ts[-8:]
        cor_op = GREEN if tipo == "BUY" else RED
        pnl_cell = (fmt_pct(pnl_pct) if pnl_pct is not None
                    else Text("—", style=DIM))
        tbl.add_row(
            h,
            Text(tipo, style=cor_op),
            fmt_brl(preco, 0),
            fmt_brl(brl),
            pnl_cell,
            Text(status, style=f"bold {cor_status}"),
        )

    # Indicador de posição na lista — mostra também as setas só se há overflow
    pos_str = f"{off + 1}-{min(off + VISIVEIS, total)}/{total}"
    seta_up   = "▲" if off > 0          else "·"
    seta_down = "▼" if off < max_off    else "·"
    titulo = (f"[bold]◆ RECENT TRADES[/]   "
              f"[{DIM}]{seta_up}k j{seta_down}  {pos_str}[/]")

    return Panel(tbl, title=titulo, border_style=MAGENTA,
                 box=box.HEAVY, padding=(0, 1))


# ── Painel EXECUTION LOG (eventos do DB com ASCII art) ────────────────────────

LOG_FILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "criptobot.log")


def _tail_log_bytes(path: str, max_bytes: int = 512 * 1024) -> list[str]:
    """Lê os últimos max_bytes do arquivo e devolve todas as linhas (sem cap em N).
    Usado pelo modo fullscreen — precisa de muito mais histórico que o painel
    de 8 linhas do dashboard normal.
    """
    if not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            tamanho = f.tell()
            buf = min(tamanho, max_bytes)
            f.seek(-buf, 2)
            blob = f.read().decode("utf-8", errors="replace")
        linhas = [l for l in blob.splitlines() if l.strip()]
        # Se cortamos no meio de uma linha, descarta a primeira (incompleta)
        if buf == max_bytes and tamanho > max_bytes and linhas:
            linhas = linhas[1:]
        return linhas
    except Exception:
        return []


def _tail_log(path: str, n: int = 15) -> list[str]:
    """Lê as últimas N linhas do arquivo de log (eficiente pra arquivos grandes)."""
    if not os.path.exists(path):
        return []
    try:
        # Lê só o final do arquivo
        with open(path, "rb") as f:
            f.seek(0, 2)
            tamanho = f.tell()
            buf_size = min(tamanho, 8192 * max(1, n // 50 + 1))
            f.seek(-buf_size, 2)
            blob = f.read().decode("utf-8", errors="replace")
        linhas = [l for l in blob.splitlines() if l.strip()]
        return linhas[-n:]
    except Exception:
        return []


def _parse_log_line(linha: str) -> tuple[str, str, str, str]:
    """
    Parser do formato: '2026-05-14 04:00:00 [INFO] [bot] mensagem aqui'
    Retorna (time, level, source, message, cor)
    """
    import re
    m = re.match(r"(\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2})) \[(\w+)\] (?:\[(\w+)\] )?(.*)", linha)
    if not m:
        return ("", "", "", linha)
    _, hora, nivel, _src, msg = m.groups()
    cor_map = {
        "DEBUG":    DIM,
        "INFO":     WHITE,
        "WARNING":  AMBER,
        "ERROR":    RED,
        "CRITICAL": RED,
    }
    cor = cor_map.get(nivel, WHITE)
    return (hora, nivel, msg, cor)


def render_modal_lucro(ctx: dict) -> Panel:
    """
    Modal de seleção do perfil de lucro mínimo por bloco. Ocupa o lugar do
    painel LOG enquanto está aberto.
    """
    atual = ctx.get("vender_bloco_pct", config.VENDER_BLOCO_LUCRO_MIN_PCT)
    tbl = Table.grid(expand=True, padding=(0, 2))
    tbl.add_column(width=4, style=f"bold {AMBER}")   # tecla
    tbl.add_column(width=8, justify="right")          # %
    tbl.add_column(width=14, style=f"bold {WHITE}")  # nome
    tbl.add_column(style=DIM)                         # descrição

    for tecla, valor, nome, desc in PERFIS_LUCRO:
        marcador = "●" if abs(valor - atual) < 0.001 else " "
        cor_marcador = GREEN if marcador == "●" else DIM
        tbl.add_row(
            f"[{tecla}]",
            Text(f"{valor:.1f}%", style=f"bold {CYAN}"),
            f"{marcador} {nome}",
            desc,
        )

    cabecalho = Text()
    cabecalho.append("◆ LUCRO MÍNIMO POR BLOCO  ", style=f"bold {MAGENTA}")
    cabecalho.append(f"(atual: {atual:.2f}%)\n", style=AMBER)
    cabecalho.append("\nEscolha um perfil:\n", style=DIM)

    rodape = Text("\n[1-4] selecionar    [Esc/q] cancelar", style=DIM)

    grupo = Group(cabecalho, tbl, rodape)
    return Panel(grupo, title="[bold]◆ AJUSTE EM TEMPO REAL[/]",
                 border_style=AMBER, box=box.DOUBLE, padding=(1, 2))


# Cores e ícones por nível/categoria do evento curado vindo do bot via WS.
EVENTO_NIVEIS = {
    "info":     (WHITE, "·"),
    "success":  (GREEN, "✓"),
    "warn":     (AMBER, "!"),
    "error":    (RED,   "✗"),
    "critical": (RED,   "✗"),
}
EVENTO_CATEGORIAS = {
    "trade":   ("TRADE",   GREEN),
    "alerta":  ("ALERTA",  RED),
    "sistema": ("SISTEMA", CYAN),
    "analise": ("ANÁLISE", AMBER),
    "config":  ("CONFIG",  MAGENTA),
}


def _eventos_atuais() -> list[dict]:
    """Pega a lista de eventos do bot via WS. Vazia se desconectado/sem dados."""
    if _bot_ws is None:
        return []
    ev = _bot_ws.get("eventos")
    if not isinstance(ev, list):
        return []
    return ev


def _render_linhas_evento(eventos: list[dict], grid: Table) -> None:
    """Renderiza eventos curados no grid (mais recente embaixo, como log)."""
    for ev in eventos:
        nivel = (ev.get("nivel") or "info").lower()
        cor, marca = EVENTO_NIVEIS.get(nivel, (WHITE, "·"))
        cat = (ev.get("categoria") or "sistema").lower()
        rotulo, cor_cat = EVENTO_CATEGORIAS.get(cat, ("·", DIM))
        grid.add_row(
            ev.get("ts", ""),
            Text(f"{marca} {rotulo}", style=f"bold {cor_cat}"),
            Text(ev.get("msg", ""), style=cor, no_wrap=True, overflow="ellipsis"),
        )


def render_log(ctx: dict) -> Panel:
    """
    Painel de log curado: mostra os eventos significativos publicados pelo bot
    via WS (compras, vendas, alertas, mudanças de config). Cabe em ~6 linhas.

    Fallback: se o WS não estiver entregando eventos (bot offline), cai para
    o tail bruto do criptobot.log — assim algo sempre aparece.
    """
    eventos = _eventos_atuais()

    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(style=DIM, width=9, no_wrap=True)   # hora
    grid.add_column(width=12, no_wrap=True)             # categoria com ícone
    grid.add_column()                                    # mensagem

    if eventos:
        _render_linhas_evento(eventos[-8:], grid)
    else:
        # Fallback bruto
        linhas_raw = _tail_log(LOG_FILE_PATH, n=8)
        if not linhas_raw:
            try:
                pred = db.predicao_atual()
            except Exception:
                pred = None
            if pred:
                try:
                    h = pred["timestamp"].split("T")[1][:8] if "T" in pred["timestamp"] else pred["timestamp"][-8:]
                except Exception:
                    h = ""
                grid.add_row(h, Text("SIG", style=cor_acao(pred.get("acao", ""))),
                             Text(f"acao={pred.get('acao')} · score={pred.get('score_compra')}/{pred.get('score_venda')}",
                                  style=WHITE))
            else:
                grid.add_row("", Text("·", style=DIM),
                             Text("aguardando eventos do bot…", style=DIM))
        else:
            for ln in linhas_raw:
                hora, nivel, msg, cor = _parse_log_line(ln)
                grid.add_row(hora, Text(nivel, style=cor),
                             Text(msg, style=cor, no_wrap=True, overflow="ellipsis"))

    titulo = "[bold]◆ EXECUTION LOG · LIVE[/]"
    if not eventos:
        titulo += f"   [{DIM}](fallback: arquivo)[/]"
    return Panel(grid, title=titulo, border_style=MAGENTA, box=box.HEAVY, padding=(0, 1))


def render_log_fullscreen(ctx: dict) -> Panel:
    """
    Painel de log em tela cheia, com scroll.

    Fonte: prefere o stream de eventos CURADOS do bot via WS (compras,
    vendas, alertas, mudanças de config — buffer de até 200 itens).
    Fallback: tail bruto do criptobot.log se WS não tem nada.
    """
    eventos = _eventos_atuais()

    altura_terminal = console.size.height
    altura_visivel  = max(5, altura_terminal - 3 - 3 - 3)

    # ── Eventos curados (preferencial) ──────────────────────────────────────
    if eventos:
        total = len(eventos)
        max_off = max(0, total - altura_visivel)
        off = max(0, min(_ui_state.get("log_scroll", 0), max_off))
        _ui_state["log_scroll"] = off

        if off == 0:
            janela = eventos[-altura_visivel:]
            primeira_idx = max(0, total - altura_visivel) + 1
        else:
            end = total - off
            start = max(0, end - altura_visivel)
            janela = eventos[start:end]
            primeira_idx = start + 1
        ultima_idx = primeira_idx + len(janela) - 1

        grid = Table.grid(expand=True, padding=(0, 1))
        grid.add_column(style=DIM, width=5,  no_wrap=True)   # #
        grid.add_column(style=DIM, width=9,  no_wrap=True)   # hora
        grid.add_column(width=12, no_wrap=True)              # categoria
        grid.add_column()                                    # mensagem

        for i, ev in enumerate(janela):
            nivel = (ev.get("nivel") or "info").lower()
            cor, marca = EVENTO_NIVEIS.get(nivel, (WHITE, "·"))
            cat = (ev.get("categoria") or "sistema").lower()
            rotulo, cor_cat = EVENTO_CATEGORIAS.get(cat, ("·", DIM))
            grid.add_row(
                str(primeira_idx + i),
                ev.get("ts", ""),
                Text(f"{marca} {rotulo}", style=f"bold {cor_cat}"),
                Text(ev.get("msg", ""), style=cor, no_wrap=True, overflow="ellipsis"),
            )

        seta_up   = "▲" if off < max_off else "·"
        seta_down = "▼" if off > 0       else "·"
        pos_str   = f"{primeira_idx}-{ultima_idx}/{total}"
        titulo = (f"[bold]◆ EXECUTION LOG · FULLSCREEN[/]   "
                  f"[{DIM}]eventos · {seta_up}k/u  j/d{seta_down}  {pos_str}[/]")
        return Panel(grid, title=titulo,
                     border_style=AMBER, box=box.HEAVY, padding=(0, 1))

    # ── Fallback: linhas cruas do arquivo ───────────────────────────────────
    linhas_raw = _tail_log_bytes(LOG_FILE_PATH, max_bytes=512 * 1024)
    total = len(linhas_raw)
    max_off = max(0, total - altura_visivel)
    off = max(0, min(_ui_state.get("log_scroll", 0), max_off))
    _ui_state["log_scroll"] = off

    if total == 0:
        return Panel(
            Text("\n   criptobot.log vazio — bot ainda não escreveu nada.\n", style=DIM),
            title="[bold]◆ EXECUTION LOG · FULLSCREEN[/]",
            border_style=MAGENTA, box=box.HEAVY, padding=(0, 1),
        )

    if off == 0:
        janela = linhas_raw[-altura_visivel:]
        primeira_idx = max(0, total - altura_visivel) + 1
    else:
        end = total - off
        start = max(0, end - altura_visivel)
        janela = linhas_raw[start:end]
        primeira_idx = start + 1
    ultima_idx = primeira_idx + len(janela) - 1

    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(style=DIM, width=5,  no_wrap=True)
    grid.add_column(style=DIM, width=9,  no_wrap=True)
    grid.add_column(width=10, no_wrap=True)
    grid.add_column()

    for i, ln in enumerate(janela):
        hora, nivel, msg, cor = _parse_log_line(ln)
        grid.add_row(
            str(primeira_idx + i),
            hora,
            Text(nivel, style=cor),
            Text(msg, style=cor, no_wrap=True, overflow="ellipsis"),
        )

    seta_up   = "▲" if off < max_off else "·"
    seta_down = "▼" if off > 0       else "·"
    pos_str   = f"{primeira_idx}-{ultima_idx}/{total}"
    titulo = (f"[bold]◆ EXECUTION LOG · FULLSCREEN[/]   "
              f"[{DIM}]arquivo · {seta_up}k/u  j/d{seta_down}  {pos_str}[/]")
    return Panel(grid, title=titulo,
                 border_style=AMBER, box=box.HEAVY, padding=(0, 1))


def render_footer_log_fullscreen(ctx: dict) -> Panel:
    """Footer minimalista quando o log está em tela cheia."""
    line = Text()
    line.append(" ⌨  ", style=f"bold {MAGENTA}")

    def atalho(t: str, d: str, cor=AMBER):
        line.append("[", style=DIM)
        line.append(t, style=f"bold {cor}")
        line.append("] ", style=DIM)
        line.append(d, style=WHITE)
        line.append("   ", style=DIM)

    atalho("Esc", "voltar", cor=GREEN)
    atalho("j/k", "linha", cor=MAGENTA)
    atalho("d/u", "página", cor=MAGENTA)
    atalho("g", "fim (live)", cor=CYAN)
    atalho("b", "topo", cor=CYAN)
    atalho("l", "fechar fullscreen")

    return Panel(line, border_style=DIM, box=box.MINIMAL, padding=(0, 1))


def make_layout_log_fullscreen() -> Layout:
    """Layout com só header (3) + log (resto) + footer (3)."""
    layout = Layout()
    layout.split_column(
        Layout(name="header",   size=3),
        Layout(name="log_full"),         # absorve toda a altura disponível
        Layout(name="footer",   size=3),
    )
    return layout


def atualizar_layout_log_fullscreen(layout: Layout, ctx: dict):
    layout["header"].update(render_header(ctx))
    layout["log_full"].update(render_log_fullscreen(ctx))
    layout["footer"].update(render_footer_log_fullscreen(ctx))


# ── Picker de paleta · fullscreen ────────────────────────────────────────────

def render_paleta_picker(ctx: dict) -> Panel:
    """Lista de paletas com swatches de cor reais e cursor de seleção.
    Live preview: as cores do dashboard inteiro mudam conforme navega.
    """
    nomes = list(PALETAS.keys())
    cursor = _ui_state.get("paleta_cursor", 0)
    cursor = max(0, min(cursor, len(nomes) - 1))

    tbl = Table.grid(expand=True, padding=(0, 1))
    tbl.add_column(width=3,  no_wrap=True)              # indicador ●
    tbl.add_column(width=3,  no_wrap=True, style=DIM)   # tecla 1-9/0
    tbl.add_column(width=14, no_wrap=True)              # nome
    tbl.add_column(width=18, no_wrap=True)              # swatches
    tbl.add_column()                                    # descrição

    for i, nome in enumerate(nomes):
        p = PALETAS[nome]
        selecionado = (i == cursor)
        marcador = Text("●" if selecionado else " ",
                        style=f"bold {p['MAGENTA']}" if selecionado else DIM)

        # Tecla de atalho 1..9, depois 0 pra 10ª, restante sem atalho numérico
        if i < 9:
            tecla = f"[{i+1}]"
        elif i == 9:
            tecla = "[0]"
        else:
            tecla = ""

        nome_estilo = f"bold {p['WHITE']}" if selecionado else p["WHITE"]
        nome_txt = Text(nome.upper(), style=nome_estilo)

        # Swatches: 5 blocos coloridos com cores chave da paleta
        sw = Text()
        for cor_chave in ("MAGENTA", "CYAN", "GREEN", "AMBER", "RED"):
            sw.append("███", style=p[cor_chave])
            sw.append(" ", style=DIM)

        desc = Text(PALETAS_DESC.get(nome, ""),
                    style=p["WHITE"] if selecionado else DIM)

        tbl.add_row(marcador, tecla, nome_txt, sw, desc)

    paleta_atual = nomes[cursor]
    titulo = (f"[bold]◆ ESCOLHA UMA PALETA[/]   "
              f"[{DIM}]preview ao vivo · {cursor+1}/{len(nomes)}  "
              f"({paleta_atual})[/]")
    return Panel(tbl, title=titulo,
                 border_style=AMBER, box=box.DOUBLE, padding=(1, 2))


def render_footer_paleta_picker(ctx: dict) -> Panel:
    """Footer minimalista durante o picker de paleta."""
    line = Text()
    line.append(" ⌨  ", style=f"bold {MAGENTA}")

    def atalho(t: str, d: str, cor=AMBER):
        line.append("[", style=DIM)
        line.append(t, style=f"bold {cor}")
        line.append("] ", style=DIM)
        line.append(d, style=WHITE)
        line.append("   ", style=DIM)

    atalho("j/k", "navegar", cor=MAGENTA)
    atalho("1-9,0", "salto direto", cor=CYAN)
    atalho("Enter", "aplicar", cor=GREEN)
    atalho("Esc", "cancelar", cor=RED)

    return Panel(line, border_style=DIM, box=box.MINIMAL, padding=(0, 1))


def make_layout_paleta_fullscreen() -> Layout:
    """Layout do picker: header + lista + footer."""
    layout = Layout()
    layout.split_column(
        Layout(name="header",     size=3),
        Layout(name="paleta_full"),
        Layout(name="footer",     size=3),
    )
    return layout


def atualizar_layout_paleta_fullscreen(layout: Layout, ctx: dict):
    layout["header"].update(render_header(ctx))
    layout["paleta_full"].update(render_paleta_picker(ctx))
    layout["footer"].update(render_footer_paleta_picker(ctx))


# ── Painel COTAS · BLOCOS DE BITCOIN ─────────────────────────────────────────

def render_cotas(ctx: dict) -> Panel:
    """
    Resumo numérico da posição agregada (sem grid visual — esse fica no painel BLOCOS).
    """
    estado_db = db.carregar_estado() or {}
    total = config.NUM_QUOTAS
    disp  = estado_db.get("quotas_disponiveis", total)
    uso   = max(0, total - disp)

    brl_inv     = estado_db.get("brl_investido", 0.0)
    pm          = estado_db.get("preco_medio", 0.0)
    btc_acum    = estado_db.get("btc_acumulado", 0.0)
    preco_atual = ctx.get("preco", 0.0)

    if btc_acum > 0 and preco_atual > 0:
        valor_atual = btc_acum * preco_atual
        pnl_brl = valor_atual - brl_inv
        pnl_pct = (pnl_brl / brl_inv * 100) if brl_inv else 0
    else:
        pnl_brl = 0.0
        pnl_pct = 0.0

    if uso == 0:
        cor_uso = DIM
    elif pnl_pct > 0.3:
        cor_uso = GREEN
    elif pnl_pct < -0.3:
        cor_uso = RED
    else:
        cor_uso = AMBER

    stats = Table.grid(expand=True, padding=(0, 1))
    stats.add_column(style=DIM)
    stats.add_column(justify="right")

    aloc_pct = uso / total * 100 if total else 0
    stats.add_row("ALLOC",
                  Text(f"{uso}/{total} · {aloc_pct:.0f}%",
                       style=cor_uso if uso else DIM))
    stats.add_row("QUOTA_BRL",
                  Text(fmt_brl(config.QUOTA_BRL), style=WHITE))
    stats.add_row("INVESTIDO",
                  Text(fmt_brl(brl_inv) if brl_inv else "—",
                       style=WHITE if brl_inv else DIM))
    if pm > 0:
        stats.add_row("PREÇO MÉDIO", Text(fmt_brl(pm, 0), style=WHITE))
        stats.add_row("BTC ACUMULADO", Text(f"{btc_acum:.8f}", style=AMBER))
        stats.add_row("PnL ABERTO",
                      Text(f"{fmt_brl(pnl_brl)}  ({pnl_pct:+.2f}%)",
                           style=GREEN if pnl_brl > 0 else RED if pnl_brl < 0 else AMBER))

    return Panel(stats,
                 title=f"[bold]◆ COTAS · {uso}/{total}[/]",
                 border_style=AMBER, box=box.HEAVY, padding=(0, 1))


# ── Painel ANALYTICS · predição do bot/LLM ───────────────────────────────────

def _parse_parecer_ia(parecer: str) -> dict:
    """Extrai (acao, confianca, motivo) do string 'IA→COMPRAR (conf 7/10): ...'"""
    import re
    out = {"acao": "", "confianca": 0, "motivo": ""}
    if not parecer:
        return out
    m = re.match(r"IA→(\S+)\s+\(conf\s+(\d+)/10\):\s*(.*)", parecer)
    if m:
        out["acao"] = m.group(1)
        out["confianca"] = int(m.group(2))
        out["motivo"] = m.group(3).strip()
    return out


def render_analytics(ctx: dict) -> Panel:
    """
    Mostra a predição mais recente:
      • Se IA está ligada (parecer_ia presente): destaca a decisão do LLM
        com barra de confiança e motivo.
      • Caso contrário: mostra a conclusão técnica do bot (ação, score,
        regime, top motivos) — exatamente o que o bot decidiu.
    """
    try:
        pred = db.predicao_atual()
    except Exception:
        pred = None

    if not pred:
        return Panel(Text("aguardando bot rodar…\n\nDB sem predições — inicie bot.py",
                          style=DIM, justify="center"),
                     title="[bold]◆ ANALYTICS[/]",
                     border_style=DIM, box=box.HEAVY, padding=(1, 1))

    # Idade da predição
    try:
        ts = datetime.fromisoformat(pred["timestamp"])
        idade_s = (datetime.now() - ts).total_seconds()
    except Exception:
        idade_s = 9999

    cor_idade = GREEN if idade_s < 30 else AMBER if idade_s < 300 else RED
    idade_txt = (f"{int(idade_s)}s" if idade_s < 60
                 else f"{int(idade_s/60)}min" if idade_s < 3600
                 else f"{int(idade_s/3600)}h")

    parecer = pred.get("parecer_ia")
    tem_ia  = bool(parecer)

    blocos = []

    # Header: ON/OFF da IA + idade
    head = Text()
    if tem_ia:
        head.append("🤖 LLM ", style=f"bold {MAGENTA}")
        head.append("ONLINE", style=f"bold {GREEN}")
    else:
        head.append("⚙  TÉCNICO ", style=f"bold {CYAN}")
        head.append("(IA off)", style=DIM)
    head.append(f"   · há ", style=DIM)
    head.append(idade_txt, style=cor_idade)
    blocos.append(head)
    blocos.append(Text(""))

    if tem_ia:
        # ── Parecer da IA destacado ──────────────────────────────────────
        info = _parse_parecer_ia(parecer)
        cor_ia = cor_acao(info["acao"])

        # Linha 1: AÇÃO da IA em destaque
        l1 = Text()
        l1.append("RECOMENDAÇÃO  ", style=DIM)
        l1.append(info["acao"] or "?", style=f"bold {cor_ia}")
        blocos.append(l1)

        # Linha 2: barra de confiança visual
        conf = info["confianca"]
        bar_len = 18
        filled = int(conf / 10 * bar_len)
        cor_conf = GREEN if conf >= 7 else AMBER if conf >= 5 else RED
        bar = Text()
        bar.append("CONFIANÇA     ", style=DIM)
        bar.append("█" * filled, style=cor_conf)
        bar.append("░" * (bar_len - filled), style=DIM)
        bar.append(f"  {conf}/10", style=f"bold {cor_conf}")
        blocos.append(bar)
        blocos.append(Text(""))

        # Motivo da IA (até 3 linhas)
        if info["motivo"]:
            blocos.append(Text("MOTIVO", style=DIM))
            blocos.append(Text(info["motivo"], style=WHITE))
    else:
        # ── Conclusão técnica do bot ──────────────────────────────────────
        sc_c = pred.get("score_compra", 0) or 0
        sc_v = pred.get("score_venda", 0) or 0
        sc_min_c = pred.get("score_min_compra", 0) or 0
        sc_min_v = pred.get("score_min_venda", 0) or 0
        acao = pred.get("acao", "AGUARDAR")
        regime = pred.get("regime", "?")

        l1 = Text()
        l1.append("CONCLUSÃO     ", style=DIM)
        l1.append(acao, style=f"bold {cor_acao(acao)}")
        blocos.append(l1)

        l2 = Text()
        l2.append("REGIME        ", style=DIM)
        l2.append(regime.replace("TENDENCIA_", ""),
                  style=cor_regime(regime))
        blocos.append(l2)

        # Scores como barra dupla compra/venda
        bar_len = 14
        f_c = min(bar_len, int((sc_c / max(sc_min_c, 1)) * bar_len / 2))
        f_v = min(bar_len, int((sc_v / max(sc_min_v, 1)) * bar_len / 2))
        sc_line = Text()
        sc_line.append("SCORES C/V    ", style=DIM)
        sc_line.append("█" * f_c, style=GREEN)
        sc_line.append("░" * (bar_len - f_c), style=DIM)
        sc_line.append(f" {sc_c}/{sc_min_c}   ", style=GREEN)
        sc_line.append("█" * f_v, style=RED)
        sc_line.append("░" * (bar_len - f_v), style=DIM)
        sc_line.append(f" {sc_v}/{sc_min_v}", style=RED)
        blocos.append(sc_line)
        blocos.append(Text(""))

        # Top motivos
        motivos = pred.get("motivos", []) or []
        if motivos:
            blocos.append(Text("MOTIVOS PRINCIPAIS", style=DIM))
            for m in motivos[:4]:
                blocos.append(Text(f"  • {m}", style=WHITE, overflow="ellipsis", no_wrap=True))

    return Panel(Group(*blocos),
                 title=f"[bold]◆ ANALYTICS · {'LLM' if tem_ia else 'BOT'}[/]",
                 border_style=MAGENTA if tem_ia else CYAN,
                 box=box.HEAVY, padding=(0, 1))


# ── Rodapé com atalhos de teclas ─────────────────────────────────────────────

def render_footer(ctx: dict) -> Panel:
    """Barra fina embaixo com os atalhos de teclado disponíveis."""
    oculto = _ui_state["ocultar"]
    estado_h = "MOSTRAR" if oculto else "OCULTAR"

    line = Text()
    line.append(" ⌨  ", style=f"bold {MAGENTA}")

    def atalho(tecla: str, descricao: str, cor=AMBER):
        line.append("[", style=DIM)
        line.append(tecla, style=f"bold {cor}")
        line.append("] ", style=DIM)
        line.append(descricao, style=WHITE)
        line.append("   ", style=DIM)

    # Botão de ajuste de lucro em DESTAQUE — primeiro, com valor atual visível
    pct_atual = ctx.get("vender_bloco_pct", config.VENDER_BLOCO_LUCRO_MIN_PCT)
    line.append("[", style=DIM)
    line.append("p", style=f"bold {GREEN}")
    line.append("] ", style=DIM)
    line.append("LUCRO ", style=f"bold {GREEN}")
    line.append(f"{pct_atual:.1f}%", style=f"bold {AMBER}")
    line.append("   ", style=DIM)

    atalho("h", f"{estado_h} saldo/lucro/btc")
    tf_cur = _ui_state.get("timeframe", "10m")
    atalho("t", f"timeframe ({tf_cur})", cor=CYAN)
    pal_cur = _ui_state.get("paleta", PALETA_DEFAULT)
    nomes_pal = list(PALETAS.keys())
    pal_idx = nomes_pal.index(pal_cur) + 1 if pal_cur in nomes_pal else 1
    pal_total = len(nomes_pal)
    atalho("c", f"tema {pal_cur} {pal_idx}/{pal_total}", cor=GREEN)
    atalho("l", "LOG fullscreen", cor=CYAN)
    atalho("q", "sair")

    # Feedback temporário (após aplicar perfil) — sobrescreve até expirar
    fb_ate = _ui_state.get("modal_feedback_ate", 0)
    if fb_ate and time.time() < fb_ate:
        fb_msg = _ui_state.get("modal_feedback", "")
        if fb_msg:
            line.append("   ✓ ", style=f"bold {GREEN}")
            line.append(fb_msg, style=f"bold {GREEN}")

    return Panel(line, border_style=DIM, box=box.MINIMAL, padding=(0, 1))


# ── Construção do layout ─────────────────────────────────────────────────────

def make_layout() -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="header",   size=3),
        Layout(name="wallet",   size=7),
        Layout(name="row1",     size=10),  # chart + orderbook + streak
        Layout(name="blocos",   size=11),  # full-width (2 fileiras de 9×4)
        Layout(name="row2",     size=11),  # analytics + signal + recent
        Layout(name="log",      size=9),   # full-width
        Layout(name="footer",   size=3),
    )
    layout["row1"].split_row(
        Layout(name="chart",     ratio=5),
        Layout(name="orderbook", ratio=2),
        Layout(name="streak",    ratio=3),
    )
    layout["row2"].split_row(
        Layout(name="analytics", ratio=3),
        Layout(name="signal",    ratio=3),
        Layout(name="recent",    ratio=5),
    )
    return layout


def atualizar_layout(layout: Layout, ctx: dict):
    layout["header"].update(render_header(ctx))
    layout["wallet"].update(render_wallet(ctx))
    layout["chart"].update(render_chart(ctx))
    layout["blocos"].update(render_blocos_compras(ctx))
    layout["orderbook"].update(render_orderbook(ctx))
    layout["streak"].update(render_streak(ctx))
    layout["signal"].update(render_indicators(ctx))
    layout["analytics"].update(render_analytics(ctx))
    layout["recent"].update(render_recent(ctx))
    # Modal "rouba" o painel de log quando aberto (área central com altura).
    if _ui_state.get("modal") == "lucro_pct":
        layout["log"].update(render_modal_lucro(ctx))
    else:
        layout["log"].update(render_log(ctx))
    layout["footer"].update(render_footer(ctx))


# ── Coleta de dados ──────────────────────────────────────────────────────────

def calcular_streak(vendas: list[dict]) -> tuple[int, str]:
    """Sequência de wins ou losses mais recente."""
    if not vendas:
        return 0, ""
    ordem = sorted(vendas, key=lambda v: v["timestamp"], reverse=True)
    tipo_atual = "WIN" if ordem[0]["lucro_brl"] > 0 else "LOSS"
    n = 0
    for v in ordem:
        atual = "WIN" if v["lucro_brl"] > 0 else "LOSS"
        if atual != tipo_atual:
            break
        n += 1
    return n, tipo_atual


def coletar(client: BinanceClient, console_ref: Optional[Console] = None) -> dict:
    ctx: dict = {}
    if console_ref is not None:
        ctx["widths"] = calcular_larguras(console_ref)
    # Altura do gráfico de preço (linhas verticais)
    ctx["chart_altura"] = 5
    # Sincroniza estado de hide com arquivo de flag (toggle externo)
    _sync_hide_from_file()

    # Status conexão com bot (informativo no header)
    ctx["bot_conectado"] = bool(_bot_ws and _bot_ws.conectado())

    # Valor atual do lucro mínimo: prefere snapshot do WS (espelha o bot ao vivo);
    # fallback pra config local (que pode estar defasado se o usuário alterou).
    cfg_ws = _bot_ws.get("config") if _bot_ws else None
    if cfg_ws and "VENDER_BLOCO_LUCRO_MIN_PCT" in cfg_ws:
        try:
            ctx["vender_bloco_pct"] = float(cfg_ws["VENDER_BLOCO_LUCRO_MIN_PCT"])
        except (TypeError, ValueError):
            ctx["vender_bloco_pct"] = config.VENDER_BLOCO_LUCRO_MIN_PCT
    else:
        ctx["vender_bloco_pct"] = config.VENDER_BLOCO_LUCRO_MIN_PCT

    # ── Preço: prefere ticker do bot (real-time) → fallback REST Binance ─────
    preco = 0.0
    ticker_ws = _bot_ws.get("ticker") if _bot_ws else None
    if ticker_ws:
        try:
            preco = float(ticker_ws.get("last_price", 0))
        except Exception:
            preco = 0.0
    if preco <= 0:
        try:
            ticker = client.ticker()
            preco = float(ticker.get("last_price", 0))
        except Exception:
            preco = 0.0
    ctx["preco"] = preco

    # ── Saldo: ainda via REST (não vem pelo WS por enquanto) ──────────────────
    try:
        brl = client.saldo_moeda("BRL")
        btc = client.saldo_moeda("BTC")
        ctx["brl"] = brl
        ctx["btc"] = btc
        ctx["saldo_total"] = brl + btc * preco
    except Exception:
        ctx["saldo_total"] = 0

    # Candles do gráfico (timeframe escolhido pelo usuário, default 10m)
    tf = _ui_state.get("timeframe", "10m")
    tf_intervalo, tf_limite, tf_titulo = TIMEFRAME_INFO.get(tf, TIMEFRAME_INFO["10m"])
    ctx["timeframe"] = tf
    ctx["timeframe_titulo"] = tf_titulo
    try:
        ctx["candles_chart"] = client.candles(intervalo=tf_intervalo, limite=tf_limite)
    except Exception:
        ctx["candles_chart"] = []

    # Candles para indicadores técnicos (sempre 1h, 250 velas — EMA200 precisa disso)
    try:
        candles_1h = client.candles(intervalo="1h", limite=250)
        ctx["candles"] = candles_1h
        try:
            candles_4h = client.candles(intervalo=config.INTERVALO_MACRO, limite=250)
        except Exception:
            candles_4h = None
        try:
            usar_ia_bak = config.USAR_IA
            config.USAR_IA = False  # dashboard nunca chama IA
            ctx["sinal"] = strategy.avaliar(candles=candles_1h, candles_macro=candles_4h,
                                            quotas_disponiveis=config.NUM_QUOTAS)
            config.USAR_IA = usar_ia_bak
        except Exception as e:
            ctx["sinal_erro"] = str(e)
    except Exception:
        ctx["candles"] = []

    # Order book
    try:
        ob = client._get("/api/v3/depth", params={"symbol": config.PAR, "limit": 10})
        ctx["orderbook"] = {
            "bids": [(float(p), float(q)) for p, q in ob.get("bids", [])][:5],
            "asks": [(float(p), float(q)) for p, q in ob.get("asks", [])][:5],
        }
    except Exception:
        ctx["orderbook"] = None

    # Histórico — só lê, não cria DB se não existir (evita recriar tabelas
    # após o usuário fazer reset do banco)
    import os as _os
    if not _os.path.exists(db.DB_PATH):
        estado, resumo, vendas = {}, {"total_compras":0,"total_vendas":0,"brl_total_comprado":0,"btc_total_comprado":0,"brl_total_vendido":0,"lucro_total":0}, []
    else:
        try:
            estado = db.carregar_estado() or {}
            resumo = db.resumo()
            vendas = db.todas_vendas()
        except Exception:
            estado, resumo, vendas = {}, {"total_compras":0,"total_vendas":0,"brl_total_comprado":0,"btc_total_comprado":0,"brl_total_vendido":0,"lucro_total":0}, []
    pnls = [v["lucro_brl"] for v in vendas]
    win = sum(1 for p in pnls if p > 0)
    win_rate = (win / len(pnls) * 100) if pnls else 0
    bruto_pos = sum(p for p in pnls if p > 0)
    bruto_neg = abs(sum(p for p in pnls if p < 0))
    pf = (bruto_pos / bruto_neg) if bruto_neg > 0 else (float("inf") if bruto_pos else 0)

    ctx["lucro_realizado"] = sum(pnls)

    # total_deposito / total_saque: prefere o snapshot do WS (espelha o bot ao
    # vivo); senão DB.
    estado_ws = _bot_ws.get("estado") if _bot_ws else None

    def _pega_estado(chave: str, default: float = 0.0) -> float:
        if estado_ws and chave in estado_ws:
            try:
                return float(estado_ws[chave])
            except (TypeError, ValueError):
                pass
        return float(estado.get(chave, default) or default)

    ctx["total_deposito"] = _pega_estado("total_deposito")
    ctx["total_saque"]    = _pega_estado("total_saque")

    # Retorno % agora é calculado sobre o capital REALMENTE depositado pelo
    # usuário (líquido de saques: deposito − saque).
    base_ret = ctx["total_deposito"] - ctx["total_saque"]
    if base_ret <= 0:
        base_ret = ctx["total_deposito"] if ctx["total_deposito"] > 0 else config.SALDO
    ctx["retorno_pct"] = (sum(pnls) / base_ret * 100) if base_ret else 0
    ctx["total_compras"] = resumo["total_compras"]
    ctx["total_vendas"] = resumo["total_vendas"]
    ctx["total_trades"] = resumo["total_compras"] + resumo["total_vendas"]
    ctx["win_rate"] = win_rate
    ctx["profit_factor"] = pf
    ctx["melhor_trade"] = max(pnls) if pnls else 0
    ctx["pior_trade"] = min(pnls) if pnls else 0
    n, tipo = calcular_streak(vendas)
    ctx["streak_atual"] = n
    ctx["streak_tipo"] = tipo

    equity, acc = [], 0
    for p in pnls:
        acc += p
        equity.append(acc)
    ctx["equity_curve"] = equity

    return ctx


# ── Main loop ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rate", type=float, default=5.0,
                        help="intervalo (s) do COLETOR LENTO — saldo/candles/orderbook/sinal/vendas. "
                             "Painéis tempo real (BTCBRL no header, execution log) ignoram esse valor.")
    parser.add_argument("--ocultar", action="store_true",
                        help="iniciar com saldo/lucro ocultos (tecla h alterna)")
    parser.add_argument("--paleta", choices=list(PALETAS.keys()), default=PALETA_DEFAULT,
                        help=f"paleta de cores inicial (tecla c alterna)")
    args = parser.parse_args()

    if args.ocultar:
        open(HIDE_FILE, "w").close()

    # 1) Carrega preferências da última sessão (paleta + timeframe)
    _carregar_preferencias()
    # 2) Flag CLI explícita sobrescreve (se usuário passou --paleta)
    cli_paleta_explicita = "--paleta" in sys.argv or "-paleta" in sys.argv
    if cli_paleta_explicita:
        aplicar_paleta(args.paleta)
        _ui_state["paleta"] = args.paleta
        _salvar_preferencias()

    client = BinanceClient()
    layout = make_layout()
    layout_log_full = make_layout_log_fullscreen()

    # Conecta no servidor WS do bot — empurra ticker/estado/sinal em tempo real.
    # Reconecta sozinho se o bot estiver offline; dashboard segue funcionando
    # via REST/SQLite até a conexão voltar.
    global _bot_ws
    if getattr(config, "BOT_WS_SERVIDOR", True):
        _bot_ws = BotWSClient(
            host=getattr(config, "BOT_WS_HOST", "127.0.0.1"),
            port=getattr(config, "BOT_WS_PORT", 8765),
        )
        # Fast-path: ao receber update, acorda o render loop pra re-desenhar
        _bot_ws.set_on_update(lambda _t: _evento_ui.set())
        _bot_ws.start()

    # Sincroniza estado inicial com arquivo (caso usuário tenha definido antes)
    _sync_hide_from_file()

    # Thread daemon de teclado
    threading.Thread(target=_keyboard_listener, daemon=True).start()

    # ── Coletor em thread separada ──────────────────────────────────────────
    # coletar() faz REST calls (saldo, candles, depth) que podem levar 1-2s.
    # Rodar isso no loop de render faz a UI travar — teclas só respondem
    # depois do REST. Aqui movemos pra uma thread daemon que atualiza um
    # snapshot compartilhado; o render loop só consome o snapshot.
    ctx_lock = threading.Lock()
    ctx_atual: dict = {}
    coletor_pronto = threading.Event()

    def _coletor():
        while True:
            try:
                novo = coletar(client, console_ref=console)
                novo["refresh_rate"] = args.rate
                with ctx_lock:
                    ctx_atual.clear()
                    ctx_atual.update(novo)
                coletor_pronto.set()
                _evento_ui.set()   # acorda o render
            except Exception as e:
                with ctx_lock:
                    ctx_atual["_erro"] = str(e)
                _evento_ui.set()
            time.sleep(args.rate)

    threading.Thread(target=_coletor, name="dashboard-collector", daemon=True).start()
    # Espera o primeiro ctx ficar pronto (até 5s) — evita render vazio inicial
    coletor_pronto.wait(timeout=5)

    # ── Render loop ─────────────────────────────────────────────────────────
    # Sempre rápido: pega snapshot do ctx atual, renderiza, dorme até 150ms
    # OU até qualquer evento de UI (tecla, novo dado, evento WS).
    RENDER_WAIT = 0.15
    modo_anterior = None
    with Live(layout, console=console, refresh_per_second=8, screen=True) as live:
        while True:
            with ctx_lock:
                ctx_snap = dict(ctx_atual)
            erro = ctx_snap.pop("_erro", None)
            modo = _ui_state.get("fullscreen")
            # Despacha layout conforme modo (normal · log)
            layout_atual = layout_log_full if modo == "log" else layout
            if modo != modo_anterior:
                live.update(layout_atual, refresh=True)
                modo_anterior = modo
            try:
                if modo == "log":
                    atualizar_layout_log_fullscreen(layout_log_full, ctx_snap or {})
                elif ctx_snap:
                    atualizar_layout(layout, ctx_snap)
                if erro:
                    err_panel = Panel(Text(f"erro: {erro}", style=RED),
                                      border_style=RED, box=box.HEAVY)
                    layout_atual["header"].update(err_panel)
            except Exception as e:
                err_panel = Panel(Text(f"erro render: {e}", style=RED),
                                  border_style=RED, box=box.HEAVY)
                layout_atual["header"].update(err_panel)

            _evento_ui.clear()
            _evento_ui.wait(timeout=RENDER_WAIT)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("[bold magenta]\ndashboard encerrado.[/]")
