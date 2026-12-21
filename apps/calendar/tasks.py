"""Recurring calendar jobs. Keep task names stable for the existing queue."""

import logging

from background_task import background

from .recurrence import generate_recurring_posts

logger = logging.getLogger(__name__)


@background(schedule=0)
def run_recurrence_cycle():
    logger.info("Generated %d recurring posts", generate_recurring_posts())
