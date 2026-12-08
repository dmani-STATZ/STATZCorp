"""
Quote Agent (Shadow mode), every 5 minutes: turns scanned supplier emails into the quotes it would
have logged (``services/agent.run_once``). Design: quote/docs/Agent.md.

Registered in ``core/management/commands/run_background_tasks.py``; driven by a ``core.ScheduledTask``
row (``name='run_quote_agent'``) seeded by ``quote/migrations/0019``. Guarded by the Quotes setting
``agent_enabled`` (the switch on the Agent page). Zero-argument; never raises.
"""
import logging

logger = logging.getLogger("quote.background_tasks")


def run_quote_agent_task() -> None:
    try:
        from quote.services.agent import run_once

        run_once()
    except Exception:
        logger.exception("[run_quote_agent] failed")
