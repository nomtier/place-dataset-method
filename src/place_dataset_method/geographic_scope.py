"""Load and evaluate deterministic GeoJSON source-selection boundaries.

Large provider snapshots are most efficiently scanned once for a union of
regions. This module implements that union without a geometry dependency. The
source adapters use polygon centroids consistently, so a point-in-polygon test
is the complete geographic decision needed at this boundary.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

from .canonical import sha256_file

Coordinate = tuple[float, float]
Ring = tuple[Coordinate, ...]


def _coordinate(value: Any) -> Coordinate:
    """Validate one GeoJSON longitude-latitude pair."""

    if not isinstance(value, list) or len(value) < 2:
        raise ValueError("GeoJSON positions must contain longitude and latitude")
    longitude, latitude = value[:2]
    if (
        isinstance(longitude, bool)
        or not isinstance(longitude, (int, float))
        or isinstance(latitude, bool)
        or not isinstance(latitude, (int, float))
    ):
        raise ValueError("GeoJSON positions must contain numeric coordinates")
    longitude = float(longitude)
    latitude = float(latitude)
    if not math.isfinite(longitude) or not math.isfinite(latitude):
        raise ValueError("GeoJSON coordinates must be finite")
    if not -180 <= longitude <= 180 or not -90 <= latitude <= 90:
        raise ValueError("GeoJSON coordinates are outside geographic bounds")
    return longitude, latitude


def _ring(value: Any) -> Ring:
    """Validate one closed GeoJSON linear ring."""

    if not isinstance(value, list):
        raise ValueError("GeoJSON polygon rings must be arrays")
    ring = tuple(_coordinate(item) for item in value)
    if len(ring) < 4 or ring[0] != ring[-1]:
        raise ValueError("GeoJSON polygon rings must be closed with four positions")
    return ring


def _point_on_segment(point: Coordinate, start: Coordinate, end: Coordinate) -> bool:
    """Treat polygon boundaries as included using stable geographic tolerance."""

    px, py = point
    ax, ay = start
    bx, by = end
    cross = (px - ax) * (by - ay) - (py - ay) * (bx - ax)
    if abs(cross) > 1e-10:
        return False
    return (
        min(ax, bx) - 1e-10 <= px <= max(ax, bx) + 1e-10
        and min(ay, by) - 1e-10 <= py <= max(ay, by) + 1e-10
    )


def _inside_ring(longitude: float, latitude: float, ring: Ring) -> bool:
    """Return whether a point is inside one ring, including antimeridian rings."""

    # Shift every ring longitude to the nearest copy around the tested point.
    # This makes a dateline-crossing ring locally continuous without changing a
    # normal polygon. Source scopes are expected to cover less than a hemisphere.
    adjusted = tuple(
        (longitude + ((x - longitude + 180) % 360) - 180, y) for x, y in ring
    )
    point = (longitude, latitude)
    inside = False
    for start, end in pairwise(adjusted):
        if _point_on_segment(point, start, end):
            return True
        ax, ay = start
        bx, by = end
        if (ay > latitude) == (by > latitude):
            continue
        crossing = ax + (latitude - ay) * (bx - ax) / (by - ay)
        if crossing >= longitude:
            inside = not inside
    return inside


@dataclass(frozen=True)
class ScopePolygon:
    """One validated polygon with an outer ring and optional holes."""

    outer: Ring
    holes: tuple[Ring, ...]
    reference_longitude: float
    minimum_longitude: float
    maximum_longitude: float
    minimum_latitude: float
    maximum_latitude: float

    @classmethod
    def from_coordinates(cls, value: Any) -> ScopePolygon:
        """Build one polygon from GeoJSON polygon coordinates."""

        if not isinstance(value, list) or not value:
            raise ValueError("GeoJSON polygons must contain an outer ring")
        outer = _ring(value[0])
        reference_longitude = outer[0][0]
        unwrapped_longitudes = tuple(
            reference_longitude + ((point[0] - reference_longitude + 180) % 360) - 180
            for point in outer
        )
        return cls(
            outer=outer,
            holes=tuple(_ring(item) for item in value[1:]),
            reference_longitude=reference_longitude,
            minimum_longitude=min(unwrapped_longitudes),
            maximum_longitude=max(unwrapped_longitudes),
            minimum_latitude=min(point[1] for point in outer),
            maximum_latitude=max(point[1] for point in outer),
        )

    def contains(self, longitude: float, latitude: float) -> bool:
        """Return whether a coordinate is inside this polygon but outside holes."""

        unwrapped_longitude = self.reference_longitude + (
            (longitude - self.reference_longitude + 180) % 360
        ) - 180
        if (
            not self.minimum_latitude <= latitude <= self.maximum_latitude
            or not self.minimum_longitude
            <= unwrapped_longitude
            <= self.maximum_longitude
        ):
            return False
        return _inside_ring(longitude, latitude, self.outer) and not any(
            _inside_ring(longitude, latitude, hole) for hole in self.holes
        )


@dataclass(frozen=True)
class GeographicScope:
    """A union of GeoJSON polygons used by both provider adapters."""

    path: Path
    polygons: tuple[ScopePolygon, ...]
    sha256: str

    def contains(self, longitude: float, latitude: float) -> bool:
        """Return whether any polygon includes the coordinate."""

        return any(polygon.contains(longitude, latitude) for polygon in self.polygons)

    def manifest_identity(self) -> dict[str, Any]:
        """Return the exact file identity stored in source adapter manifests."""

        return {
            "filename": self.path.name,
            "polygons": len(self.polygons),
            "sha256": self.sha256,
        }


def _geometry_polygons(geometry: Any) -> list[ScopePolygon]:
    """Convert one Polygon or MultiPolygon geometry into scope polygons."""

    if not isinstance(geometry, dict):
        raise ValueError("GeoJSON features must contain a geometry object")
    kind = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if kind == "Polygon":
        return [ScopePolygon.from_coordinates(coordinates)]
    if kind == "MultiPolygon":
        if not isinstance(coordinates, list) or not coordinates:
            raise ValueError("GeoJSON MultiPolygon must contain polygons")
        return [ScopePolygon.from_coordinates(item) for item in coordinates]
    raise ValueError("source scope supports only GeoJSON Polygon and MultiPolygon")


def load_geographic_scope(path: Path | None) -> GeographicScope | None:
    """Load a Polygon, MultiPolygon, Feature, or FeatureCollection scope file."""

    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read geographic scope {path}: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError("geographic scope must contain a GeoJSON object")
    kind = payload.get("type")
    if kind == "FeatureCollection":
        features = payload.get("features")
        if not isinstance(features, list) or not features:
            raise ValueError("GeoJSON FeatureCollection must contain features")
        polygons = [
            polygon
            for feature in features
            for polygon in _geometry_polygons(
                feature.get("geometry") if isinstance(feature, dict) else None
            )
        ]
    elif kind == "Feature":
        polygons = _geometry_polygons(payload.get("geometry"))
    else:
        polygons = _geometry_polygons(payload)
    if not polygons:
        raise ValueError("geographic scope contains no polygons")
    return GeographicScope(path.resolve(), tuple(polygons), sha256_file(path))


def inside_scope(
    longitude: float,
    latitude: float,
    bbox: tuple[float, float, float, float] | None,
    geographic_scope: GeographicScope | None,
) -> bool:
    """Apply exactly one optional bbox or GeoJSON source scope."""

    if bbox is not None and geographic_scope is not None:
        raise ValueError("bbox and GeoJSON source scope are mutually exclusive")
    if geographic_scope is not None:
        return geographic_scope.contains(longitude, latitude)
    from .source_adapter import inside_bbox

    return inside_bbox(longitude, latitude, bbox)
