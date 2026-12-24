class ADCTLError(Exception):
    """Base exception for adctl operations."""


class PermissionDeniedError(ADCTLError):
    exit_code = 5


class ResourceNotFoundError(ADCTLError):
    exit_code = 6


class OperationConflictError(ADCTLError):
    exit_code = 7


class InvalidArgumentError(ADCTLError):
    exit_code = 2


class ProfileLockTimeoutError(ADCTLError):
    exit_code = 8
