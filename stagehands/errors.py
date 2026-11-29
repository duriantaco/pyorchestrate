class OrchestrateError(Exception):
    """An operation failed with a message suitable for the CLI."""


class HistoryUnavailable(OrchestrateError):
    """The saved provider conversation cannot be opened by its exact binding."""
