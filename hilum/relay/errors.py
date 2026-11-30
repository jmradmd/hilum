class RelayError(Exception):
    def __init__(self, status, code, message, **context):
        super().__init__(message)
        self.status = status
        self.error = {"code": code, "message": message, **context}


def require(condition, message="Action is not permitted"):
    if not condition:
        raise RelayError(403, "NOT_PERMITTED", message)


def invalid(message):
    raise RelayError(422, "INVALID_REQUEST", message)
