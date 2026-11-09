"""`python -m node_agent`: sample the node and publish it to the KV bucket NODE_STATE. No arguments, no database, no Kubernetes API."""
from __future__ import annotations

import sys
import threading

from .agent import Agent
from .collect import Collector
from .config import Config
from .httpd import serve_http
from .log import log
from .metrics import Metrics
from .publisher import NatsKvPublisher


def main() -> int:
    cfg = Config.from_env()
    metrics = Metrics()
    publisher = NatsKvPublisher(cfg.nats_url, cfg.bucket)
    publisher.start()
    agent = Agent(cfg, Collector(cfg), publisher, metrics)
    httpd = serve_http(cfg.http_port, agent.healthy, metrics)
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    try:
        return agent.run()
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    sys.exit(main())
