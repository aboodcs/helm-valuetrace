"""Opaque, non-serializable bearer capabilities for the trusted process only.

This prevents accidental representations/copies, not inspection by code in the
same process. It is not a substitute for process and credential isolation.
"""

from .client import GitHubAPIError


class Secret:
    __slots__ = ("__value",)

    def __init__(self, value):
        # Header safety only; neither a prefix nor a length authenticates a token.
        if type(value) is not str or not value or any(not 33 <= ord(c) <= 126 for c in value):
            raise GitHubAPIError("invalid_response")
        self.__value = value

    def __repr__(self):
        return "<protected credential>"

    __str__ = __repr__

    def __copy__(self):
        raise TypeError("CREDENTIAL_COPY_DISABLED")

    def __deepcopy__(self, memo):
        raise TypeError("CREDENTIAL_COPY_DISABLED")

    def __reduce_ex__(self, protocol):
        raise TypeError("CREDENTIAL_SERIALIZATION_DISABLED")

    def _authorization_value(self):
        """Only the trusted HTTP boundary may turn this capability into a header."""
        return self.__value
