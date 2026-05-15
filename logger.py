"""
Logger colorido para o CriptoBot.

Cada logger emite em DOIS destinos:
  1. stdout (colorido, INFO+) — pra console interativa
  2. arquivo criptobot.log rotacionado (limpo, INFO+) — pro dashboard fazer tail
     e pra histórico persistente (rotação a 5 MB, mantém 3 backups)
"""
import logging
import os
from logging.handlers import RotatingFileHandler

import colorlog

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "criptobot.log")

_stream_handler = None
_file_handler   = None


def _get_handlers():
    global _stream_handler, _file_handler
    if _stream_handler is None:
        _stream_handler = colorlog.StreamHandler()
        _stream_handler.setFormatter(colorlog.ColoredFormatter(
            "%(log_color)s%(asctime)s [%(levelname)s] %(message)s%(reset)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            log_colors={
                "DEBUG":    "cyan",
                "INFO":     "white",
                "WARNING":  "yellow",
                "ERROR":    "red",
                "CRITICAL": "bold_red",
            },
        ))
        _stream_handler.setLevel(logging.INFO)
    if _file_handler is None:
        try:
            _file_handler = RotatingFileHandler(
                LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
            )
            _file_handler.setFormatter(logging.Formatter(
                "%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            ))
            _file_handler.setLevel(logging.INFO)
        except Exception:
            _file_handler = None  # se não conseguir escrever, segue só com stream
    return _stream_handler, _file_handler


def get_logger(name: str = "criptobot") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger  # já configurado

    logger.setLevel(logging.DEBUG)
    logger.propagate = False  # evita duplicar via root logger
    stream, file = _get_handlers()
    logger.addHandler(stream)
    if file is not None:
        logger.addHandler(file)
    return logger
