"""Configuration for CaloGraph-owned application loggers only."""

import logging

_APPLICATION_LOGGER_NAMES = ("calograph", "app")
_APPLICATION_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


def configure_application_loggers(level: str) -> None:
    normalized = level.upper()
    if normalized not in _APPLICATION_LEVELS:
        raise ValueError("unsupported application log level")
    numeric_level = logging.getLevelNamesMapping()[normalized]
    for name in _APPLICATION_LOGGER_NAMES:
        logging.getLogger(name).setLevel(numeric_level)
