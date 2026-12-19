"""Strict source identity and release-evidence contract."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .canonical import sha256_file

SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_PUBLICATION_EVIDENCE_ROLES = frozenset(
    {
        "apache-license",
        "cdla-license",
        "coverage",
        "foursquare-notice",
        "odbl-license",
        "overture-attribution",
    }
)


def _strict_keys(raw: dict[str, Any], allowed: set[str], context: str) -> None:
    """Reject fields not declared by one release-contract object."""

    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"{context} has unknown fields: {', '.join(unknown)}")


def _required_string(raw: dict[str, Any], field: str, context: str) -> str:
    """Return one non-empty string from a release-contract object."""

    value = raw.get(field)
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{context}.{field} must be a non-empty string")
    return value


def _sha256(raw: dict[str, Any], field: str, context: str) -> str:
    """Return one lowercase SHA-256 digest."""

    value = _required_string(raw, field, context).lower()
    if SHA256_PATTERN.fullmatch(value) is None:
        raise ValueError(f"{context}.{field} must be a SHA-256 digest")
    return value


@dataclass(frozen=True)
class SourceIdentity:
    """Immutable upstream and canonical identity for one provider input."""

    provider: str
    release_id: str
    source_uri: str
    raw_sha256: str
    canonical_sha256: str
    license: str
    attribution: str

    @classmethod
    def from_dict(cls, provider: str, raw: Any) -> SourceIdentity:
        """Validate one provider source identity."""

        if not isinstance(raw, dict):
            raise ValueError(f"sources.{provider} must be an object")
        _strict_keys(
            raw,
            {
                "release_id",
                "source_uri",
                "raw_sha256",
                "canonical_sha256",
                "license",
                "attribution",
            },
            f"sources.{provider}",
        )
        return cls(
            provider=provider,
            release_id=_required_string(raw, "release_id", f"sources.{provider}"),
            source_uri=_required_string(raw, "source_uri", f"sources.{provider}"),
            raw_sha256=_sha256(raw, "raw_sha256", f"sources.{provider}"),
            canonical_sha256=_sha256(raw, "canonical_sha256", f"sources.{provider}"),
            license=_required_string(raw, "license", f"sources.{provider}"),
            attribution=_required_string(raw, "attribution", f"sources.{provider}"),
        )

    def as_dict(self) -> dict[str, str]:
        """Return canonical manifest form."""

        return {
            "release_id": self.release_id,
            "source_uri": self.source_uri,
            "raw_sha256": self.raw_sha256,
            "canonical_sha256": self.canonical_sha256,
            "license": self.license,
            "attribution": self.attribution,
        }


@dataclass(frozen=True)
class EvidenceFile:
    """One immutable coverage, license, attribution, or notice artifact."""

    role: str
    path: Path
    sha256: str

    @classmethod
    def from_dict(cls, raw: Any, index: int) -> EvidenceFile:
        """Validate one evidence entry and block path traversal."""

        context = f"evidence[{index}]"
        if not isinstance(raw, dict):
            raise ValueError(f"{context} must be an object")
        _strict_keys(raw, {"role", "path", "sha256"}, context)
        path = Path(_required_string(raw, "path", context))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{context}.path must stay inside the evidence root")
        return cls(
            role=_required_string(raw, "role", context),
            path=path,
            sha256=_sha256(raw, "sha256", context),
        )

    def as_dict(self) -> dict[str, str]:
        """Return canonical manifest form."""

        return {"role": self.role, "path": self.path.as_posix(), "sha256": self.sha256}


@dataclass(frozen=True)
class ReleaseSpec:
    """Complete operator-supplied identity for one provider dataset release."""

    release_id: str
    mode: str
    coverage: dict[str, Any]
    sources: dict[str, SourceIdentity]
    evidence: tuple[EvidenceFile, ...]

    @classmethod
    def from_dict(cls, raw: Any) -> ReleaseSpec:
        """Validate one decoded release specification."""

        if not isinstance(raw, dict):
            raise ValueError("release spec must be an object")
        _strict_keys(
            raw,
            {
                "schema_version",
                "release_id",
                "mode",
                "coverage",
                "sources",
                "evidence",
            },
            "release spec",
        )
        if raw.get("schema_version") != 1:
            raise ValueError("release spec must use schema_version 1")
        mode = _required_string(raw, "mode", "release spec")
        if mode not in {"fixture", "publication"}:
            raise ValueError("release spec mode must be fixture or publication")
        coverage = raw.get("coverage")
        if not isinstance(coverage, dict) or not coverage:
            raise ValueError("release spec coverage must be a non-empty object")
        sources_raw = raw.get("sources")
        if not isinstance(sources_raw, dict) or set(sources_raw) != {"osm", "overture"}:
            raise ValueError("release spec sources must contain only osm and overture")
        sources = {
            provider: SourceIdentity.from_dict(provider, sources_raw[provider])
            for provider in ("osm", "overture")
        }

        evidence_raw = raw.get("evidence")
        if not isinstance(evidence_raw, list):
            raise ValueError("release spec evidence must be an array")
        evidence = tuple(
            EvidenceFile.from_dict(item, index)
            for index, item in enumerate(evidence_raw)
        )
        paths = [item.path for item in evidence]
        if len(paths) != len(set(paths)):
            raise ValueError("release spec evidence paths must be unique")
        if mode == "publication":
            roles = {item.role for item in evidence}
            missing = sorted(REQUIRED_PUBLICATION_EVIDENCE_ROLES - roles)
            if missing:
                raise ValueError(
                    "publication release is missing evidence roles: "
                    + ", ".join(missing)
                )

        return cls(
            release_id=_required_string(raw, "release_id", "release spec"),
            mode=mode,
            coverage=coverage,
            sources=sources,
            evidence=evidence,
        )

    def verify_files(
        self,
        provider_paths: dict[str, Path],
        evidence_root: Path,
    ) -> None:
        """Verify canonical provider inputs and every declared evidence file."""

        for provider, source in self.sources.items():
            actual = sha256_file(provider_paths[provider])
            if actual != source.canonical_sha256:
                raise ValueError(
                    f"{provider} canonical input does not match its release spec"
                )
        for evidence in self.evidence:
            path = evidence_root / evidence.path
            if not path.is_file():
                raise ValueError(f"missing evidence file: {evidence.path}")
            if sha256_file(path) != evidence.sha256:
                raise ValueError(f"evidence hash mismatch: {evidence.path}")

    def as_dict(self) -> dict[str, Any]:
        """Return canonical manifest form."""

        return {
            "schema_version": 1,
            "release_id": self.release_id,
            "mode": self.mode,
            "coverage": self.coverage,
            "sources": {
                provider: self.sources[provider].as_dict()
                for provider in ("osm", "overture")
            },
            "evidence": [item.as_dict() for item in self.evidence],
        }
