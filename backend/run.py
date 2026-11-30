"""Entry point: WSGI server for the VisualSVN Admin Console."""
from __future__ import annotations

import logging
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# Dependencies are vendored next to the application so the console works under
# SYSTEM (or any service account) without a machine-wide pip install.
VENDOR = os.path.join(HERE, "vendor")
if os.path.isdir(VENDOR):
    sys.path.insert(0, VENDOR)
sys.path.insert(0, HERE)

import config  # noqa: E402


def main() -> None:
    config.ensure_dirs()
    from logging.handlers import RotatingFileHandler
    import threading

    config.ensure_dirs()
    handler = RotatingFileHandler(config.LOG_PATH, maxBytes=20 * 1024 * 1024, backupCount=10, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    errors = RotatingFileHandler(config.LOG_PATH + ".errors", maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8")
    errors.setLevel(logging.ERROR)
    errors.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(errors)
    threading.excepthook = lambda args: logging.error(
        "uncaught thread exception in %s", args.thread.name if args.thread else "?", exc_info=args.exc_value
    )
    import app as application  # noqa: E402

    application.create_app()

    import indexer

    indexer.start()

    from waitress import serve

    logging.info("admin console listening on %s:%s (dev=%s)", config.HOST, config.PORT, config.DEV_MODE)
    serve(application.app, host=config.HOST, port=config.PORT, threads=16,
          channel_timeout=120, ident="VisualSVN-Admin",
          # Apache overwrites X-Forwarded-Proto on every request; keep the
          # header visible to the app instead of letting waitress consume it,
          # so HTTPS cookies can be flagged Secure.
          clear_untrusted_proxy_headers=False)


if __name__ == "__main__":
    main()
