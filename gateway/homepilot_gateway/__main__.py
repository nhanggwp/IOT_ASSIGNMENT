"""``python -m homepilot_gateway`` / ``homepilot-gateway`` entry point."""

from __future__ import annotations

import sys


def main() -> int:
    import uvicorn

    from .config import get_settings

    settings = get_settings()
    uvicorn.run(
        "homepilot_gateway.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        reload=settings.environment == "dev",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
