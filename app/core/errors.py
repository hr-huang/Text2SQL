class ServiceError(Exception):
    """An error whose code and message are safe to return to callers."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)
