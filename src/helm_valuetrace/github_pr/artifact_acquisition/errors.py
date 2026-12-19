"""Fixed public failures; no signed URLs, paths, response bodies or exception chains."""

from functools import wraps

from helm_valuetrace.github_pr.client import API_ERROR_KINDS, GitHubAPIError

_CODES = frozenset(
    (
        "INVALID_REQUEST",
        "READ_AUTHORIZATION_REQUIRED",
        "INVALID_READ_APPROVAL",
        "AUTHORIZATION_CHANGED",
        "UNVERIFIED_PRODUCER",
        "METADATA_MISMATCH",
        "STALE_CONTEXT",
        "ARTIFACT_EXPIRED",
        "RESOURCE_LIMIT",
        "DEADLINE_EXCEEDED",
        "REDIRECT_REJECTED",
        "DOWNLOAD_FAILED",
        "INTERRUPTED_DOWNLOAD",
        "INVALID_ARCHIVE",
        "ARCHIVE_INTEGRITY_FAILED",
        "INVALID_REPORT",
        "REPORT_INTEGRITY_FAILED",
        "INCOMPLETE_ANALYSIS",
        "MARKDOWN_MISMATCH",
        "INVALID_READ_SCOPE",
        "SIGNER_UNAVAILABLE",
        "VERIFICATION_FAILED",
    )
) | frozenset("GITHUB_" + code.upper() for code in API_ERROR_KINDS)


class ArtifactAcquisitionError(Exception):
    def __init__(self, code, retry_after_seconds=None):
        self.code = code if type(code) is str and code in _CODES else "VERIFICATION_FAILED"
        self.retry_after_seconds = (
            retry_after_seconds
            if type(retry_after_seconds) is int and 0 <= retry_after_seconds <= 3600
            else None
        )
        super().__init__(self.code)


def check(condition, code):
    if not condition:
        raise ArtifactAcquisitionError(code)


def safe(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        code, hint = "VERIFICATION_FAILED", None
        try:
            return function(*args, **kwargs)
        except ArtifactAcquisitionError as error:
            code, hint = error.code, error.retry_after_seconds
        except GitHubAPIError as error:
            code, hint = "GITHUB_" + error.kind.upper(), error.retry_after
        except TimeoutError:
            code = "DEADLINE_EXCEEDED"
        except Exception:
            pass
        args = kwargs = None
        raise ArtifactAcquisitionError(code, hint)

    return wrapped
