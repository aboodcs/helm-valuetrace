"""Offline-tested, bounded acquisition; no network client or authority installed by default."""

from .auth import ArtifactReadCredentialIssuer
from .errors import ArtifactAcquisitionError
from .models import (
    ArtifactLimits,
    ArtifactMetadata,
    ArtifactRequest,
    DownloadPolicy,
    ProducerApproval,
    ReadAccessApproval,
    ReadOnlyArtifactCredentials,
    VerifiedArtifact,
)
from .report import canonical_artifact
from .service import ArtifactAcquirer

__all__ = [
    "ArtifactAcquirer",
    "ArtifactAcquisitionError",
    "ArtifactLimits",
    "ArtifactMetadata",
    "ArtifactReadCredentialIssuer",
    "ArtifactRequest",
    "DownloadPolicy",
    "ProducerApproval",
    "ReadAccessApproval",
    "ReadOnlyArtifactCredentials",
    "VerifiedArtifact",
    "canonical_artifact",
]
