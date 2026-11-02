import os

from pq_service import log

log.QUIET = os.environ.get("PQ_TEST_LOG") != "1"
