from __future__ import annotations

import os
import socket
import time

from .enterprise import EnterpriseCacheService


def main() -> None:
    consumer = os.getenv("CACHE_CONSUMER", f"cache-worker-{socket.gethostname()}")
    service = EnterpriseCacheService()
    while True:
        try:
            service.process_writeback_next(consumer)
        except Exception:
            time.sleep(1.0)


if __name__ == "__main__":
    main()
