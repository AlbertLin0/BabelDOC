"""日志模块，支持结构化输出和色彩控制。"""
import logging
import sys
from src.config.settings import settings


def setup_logger(name: str = "doc_translate", level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)

    # 根据 settings 决定日志级别
    if settings.DEBUG:
        effective_level = logging.DEBUG
    else:
        effective_level = getattr(logging, getattr(settings, "LOG_LEVEL", "INFO").upper(), level)

    # 每次都确保 logger 和 handler 的 level 正确（不依赖 if not handlers）
    logger.setLevel(effective_level)

    # 禁用 propagate，防止日志向根 logger 传播时被意外过滤或重复输出
    logger.propagate = False

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter(
            fmt="[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
        handler.setFormatter(formatter)
        handler.setLevel(effective_level)  # ✅ 显式设置 handler level
        logger.addHandler(handler)
    else:
        # ✅ 即使 handler 已存在，也要更新其 level
        for h in logger.handlers:
            h.setLevel(effective_level)

    return logger


logger = setup_logger()