"""CalorieTrack: a microservice system for tracking calorie intake.

One package holds the code of every service; each service is built into its own image
and runs as its own container. The ``SERVICE_NAME`` environment variable selects
which service to start.
"""

import uvicorn

from calorie_tracker.shared.config import Settings


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(
        f"calorie_tracker.{settings.service_name}.app:app",
        host="0.0.0.0",  # noqa: S104
        port=settings.service_port,
        log_config=None,
        access_log=False,
    )
