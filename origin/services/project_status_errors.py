"""The refusal the project status services raise (statuses and their quick actions)."""


class StatusError(Exception):
    def __init__(self, message: str, *, code: str, status: int = 400, **extra):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.extra = extra
