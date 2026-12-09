"""The one error type shared by the CLI, API and agent."""


class KartaError(Exception):
    """A failure with a stable code and a message safe to show the caller.

    Attributes:
        code: Stable machine-readable error code.
        message: Human-readable description without secrets.
        status: HTTP status used when the error reaches the API.

    """

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        """Initialise the error.

        Args:
            code (str): Stable machine-readable error code.
            message (str): Human-readable description.
            status (int): HTTP status code.

        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
