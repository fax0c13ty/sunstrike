"""Shared lease and failure policy for the Python workers."""

import logging
import re

from ._resp import BrokerError

logger = logging.getLogger("sunstrike.worker")


def lost_lease(queue: str, receipt: int, once: bool) -> None:
    if once:
        raise BrokerError("Task receipt no longer valid")
    logger.warning("Lost lease on %s (receipt %s)", queue, receipt)


def milliseconds(text: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,10})(ms|s|m|h|d)", text)
    if not match:
        raise ValueError("Expected a duration such as 250ms, 30s or 5m")
    units = {"ms": 1, "s": 1000, "m": 60000, "h": 3600000, "d": 86400000}
    value = int(match[1]) * units[match[2]]
    if value > 365 * units["d"]:
        raise ValueError("Maximum duration is 365 days")
    return value


def policy(queue, once, lease, retries, retry_delay, dead_letter):
    interval = milliseconds(lease) / 3000
    milliseconds(retry_delay)
    if retries is None and not once:
        retries = 3
    if retries is not None and (type(retries) is not int or not 0 <= retries <= 1000):
        raise ValueError("retries must be an integer from 0 to 1000")
    dead = queue + ":dead" if dead_letter is None else dead_letter
    if not dead or dead == queue:
        raise ValueError("Select a separate nonempty dead-letter queue")
    return interval, retries, dead
