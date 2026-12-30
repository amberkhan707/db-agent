"""Optional operational usage logs. Keep prompts, model output and database rows private."""
import logging

from backend.llm.client import Attempt

logger = logging.getLogger("uvicorn.error")


def log_usage(job_id: str, calls: tuple[Attempt, ...]) -> None:
    metrics = [c.metrics for c in calls]
    known = all(m and m.projected_usd is not None for m in metrics)
    logger.info("Completed job %s calls=%d input=%s output=%s projected_usd=%s", job_id, len(metrics),
                sum(m.input_tokens for m in metrics) if known else "unknown",
                sum(m.output_tokens for m in metrics) if known else "unknown",
                sum(m.projected_usd for m in metrics) if known else "unknown")
