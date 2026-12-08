"""
Quote Agent (Shadow mode), every 5 minutes. Two independent jobs, each behind its own switch:
  * inbox (``services/agent.run_once``, setting ``agent_enabled``): scanned supplier emails -> the quotes
    it would have logged (Phase 2);
  * RFQs (``services/agent_rfq.run_once``, setting ``agent_rfq_enabled``): new solicitations -> the
    suppliers it would have sent an RFQ to (Phase 1). Nothing is sent.
Design: quote/docs/Agent.md.

Registered in ``core/management/commands/run_background_tasks.py``; driven by a ``core.ScheduledTask``
row (``name='run_quote_agent'``) seeded by ``quote/migrations/0019``. Guarded by
the two switches on the Agent pages. Zero-argument; never raises; one job failing never stops the other.
"""
import logging

logger = logging.getLogger("quote.background_tasks")


def run_quote_agent_task() -> None:
    try:
        from quote.services.agent import run_once

        run_once()
    except Exception:
        logger.exception("[run_quote_agent] inbox job failed")
    try:
        from quote.services.agent_rfq import run_once as run_rfq_once

        run_rfq_once()
    except Exception:
        logger.exception("[run_quote_agent] RFQ job failed")
