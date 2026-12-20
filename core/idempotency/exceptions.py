class IdempotencyError(Exception):
    """Base exception for idempotency application failures."""


class IdempotencyKeyReuseError(IdempotencyError):
    """The scoped key already belongs to a different request identity."""


class IdempotencyRecordNotFound(IdempotencyError):
    """The requested idempotency record does not exist."""


class IdempotencyLeaseLost(IdempotencyError):
    """The caller no longer owns the active execution lease."""


class InvalidIdempotencyRequest(IdempotencyError, ValueError):
    """The supplied idempotency command is invalid."""
