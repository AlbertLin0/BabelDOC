import asyncio
import logging

from babeldoc.config.config import get_config
from babeldoc.schedule.schedule import Schedule


config = get_config()
schedule = Schedule.get_instance()

# 并发控制：同一时刻最多同时处理的翻译任务数
CONCURRENCY_LIMIT = getattr(config, "concurrency_limit", 5)
semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)

logger = logging.getLogger("数科调度翻译服务")

if config.debug is True:
    logging.basicConfig(level=logging.DEBUG)
else: 
    logging.basicConfig(level=logging.INFO)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)