"""日志配置：时间 | 级别 | 模块 | 消息；文件轮转（5MB × 30）。(FR-8)"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(log_file: Path | None = None, verbose: bool = False) -> None:
    """配置 photoframe 日志命名空间；重复调用会替换旧 handler。"""
    logger = logging.getLogger("photoframe")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(FORMAT, datefmt=DATEFMT)

    stream = logging.StreamHandler(sys.stderr)
    stream.setLevel(logging.DEBUG if verbose else logging.WARNING)
    stream.setFormatter(formatter)
    logger.addHandler(stream)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=30,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)


def close_logging() -> None:
    """关闭并移除 photoframe 命名空间的 handler（CLI 命令结束时调用，确保文件句柄释放）。"""
    logger = logging.getLogger("photoframe")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
