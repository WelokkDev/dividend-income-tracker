class NotFound(LookupError):
    """The message names what is missing."""


class Refused(Exception):
    """The request conflicts with what is recorded. The message says why."""


class ProviderFailed(Exception):
    """The market data provider could not answer."""

    def __init__(self, provider_name: str) -> None:
        super().__init__(f"{provider_name} could not be reached. Try again.")
