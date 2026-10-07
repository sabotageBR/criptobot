#!/usr/bin/env python3
"""
Registra um depósito que você fez na corretora, somando ao campo
`total_deposito` do estado do bot.

Uso:
    python registrar_deposito.py 100              # soma R$100,00
    python registrar_deposito.py 392,15           # soma R$392,15 (vírgula OK)
    python registrar_deposito.py --listar         # só mostra o valor atual
    python registrar_deposito.py --set 1500       # SOBRESCREVE pra R$1500
                                                  # (use com cuidado — perde
                                                  #  histórico de depósitos)
"""
import argparse
import sys

import database as db


def _parse_brl(s: str) -> float:
    """Aceita '100', '100.50', '100,50', 'R$ 100,50'."""
    s = s.strip().replace("R$", "").replace(" ", "")
    # Se tem , E . assume formato BR: 1.234,56 → 1234.56
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    return float(s)


def main():
    parser = argparse.ArgumentParser(
        description="Registra depósito no total_deposito do bot.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("valor", nargs="?",
                        help="valor a SOMAR (BRL). Ex: 100, 392,15, R$ 50.00")
    parser.add_argument("--listar", action="store_true",
                        help="só mostra o total_deposito atual")
    parser.add_argument("--set", dest="forca", metavar="VALOR",
                        help="SOBRESCREVE total_deposito pra esse valor "
                             "(em vez de somar)")
    args = parser.parse_args()

    estado = db.carregar_estado() or {}
    atual = float(estado.get("total_deposito", 0) or 0)

    if args.listar and not args.valor and not args.forca:
        print(f"total_deposito atual: R${atual:,.2f}")
        return

    if args.forca is not None:
        novo = _parse_brl(args.forca)
        db.salvar_estado({"total_deposito": novo})
        print(f"total_deposito SOBRESCRITO: R${atual:,.2f} → R${novo:,.2f}")
        return

    if not args.valor:
        parser.print_help()
        sys.exit(1)

    acrescimo = _parse_brl(args.valor)
    novo = atual + acrescimo
    db.salvar_estado({"total_deposito": novo})

    print(f"total_deposito anterior: R${atual:,.2f}")
    print(f"depósito adicionado:    R${acrescimo:,.2f}")
    print(f"total_deposito novo:    R${novo:,.2f}")


if __name__ == "__main__":
    main()
