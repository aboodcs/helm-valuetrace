"""Fixed public diagnostics; never retain bearer input or provider exceptions."""

from functools import wraps

_CODES = frozenset(
    (
        "INVALID_POLICY",
        "INVALID_TOKEN",
        "CRYPTO_UNAVAILABLE",
        "INVALID_SIGNATURE",
        "KEY_UNAVAILABLE",
        "UNAPPROVED_KEY",
        "INVALID_CLAIMS",
        "IDENTITY_MISMATCH",
        "TOKEN_LIFETIME",
        "REPLAY",
        "REPLAY_UNAVAILABLE",
        "UNVERIFIED_IDENTITY",
        "UNVERIFIED_PROVENANCE",
        "PROVENANCE_MISMATCH",
        "STALE_CONTEXT",
        "APPROVAL_REQUIRED",
        "INVALID_SCOPE",
        "VERIFICATION_FAILED",
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_TIMEOUT",
        "INVALID_PROVIDER_EVIDENCE",
        "POLICY_REVOKED",
        "AUDIT_UNAVAILABLE",
    )
)


class IdentityVerificationError(Exception):
    def __init__(self, code):
        self.code = code if type(code) is str and code in _CODES else "VERIFICATION_FAILED"
        super().__init__(self.code)


def check(condition, code="INVALID_POLICY"):
    if not condition:
        raise IdentityVerificationError(code)


def sanitized(method):
    @wraps(method)
    def call(*args, **kwargs):
        code = "VERIFICATION_FAILED"
        try:
            return method(*args, **kwargs)
        except IdentityVerificationError as error:
            code = error.code
        except Exception:
            pass
        # Raise outside the handler: no __context__, provider body or raw token in args.
        args = kwargs = None
        raise IdentityVerificationError(code)

    return call


class ProtectedHandle:
    """Process-local verification capability; hostile same-process code is out of scope."""

    def __repr__(self):
        return "<protected verified evidence>"

    __str__ = __repr__

    def __reduce_ex__(self, protocol):
        raise TypeError("EVIDENCE_SERIALIZATION_DISABLED")

    def __copy__(self):
        raise TypeError("EVIDENCE_COPY_DISABLED")

    def __deepcopy__(self, memo):
        raise TypeError("EVIDENCE_COPY_DISABLED")
