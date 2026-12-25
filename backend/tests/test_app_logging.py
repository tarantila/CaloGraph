from __future__ import annotations

import logging

from app.logging_config import configure_application_loggers


def test_application_log_level_is_scoped_to_owned_namespaces() -> None:
    root = logging.getLogger().level
    sql_level = logging.getLogger("sqlalchemy.engine").level
    calograph_level = logging.getLogger("calograph").level
    app_level = logging.getLogger("app").level
    configure_application_loggers("debug")
    try:
        assert logging.getLogger("calograph").level == logging.DEBUG
        assert logging.getLogger("app").level == logging.DEBUG
        assert logging.getLogger().level == root
        assert logging.getLogger("sqlalchemy.engine").level == sql_level
    finally:
        logging.getLogger("calograph").setLevel(calograph_level)
        logging.getLogger("app").setLevel(app_level)
