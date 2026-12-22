"""Depth/normal edge maps and query sampling across source, target, and reference frames."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from .transforms import Sample


@dataclass
class QuerySet:
    yx: np.ndarray  # [N, 2] source pixels (row, column)
    source_frame: np.ndarray
    target_frame: np.ndarray
    reference_frame: np.ndarray
    track_ids: np.ndarray  # -1 for queries without a track

    @classmethod
    def from_pixels(cls, yx, frames) -> QuerySet:
        source = np.broadcast_to(np.asarray(frames, dtype=np.int64), (len(yx),)).copy()
        return cls(yx, source, source.copy(), source.copy(), np.full(len(yx), -1))

    @classmethod
    def empty(cls) -> QuerySet:
        z = np.zeros(0, dtype=np.int64)
        return cls(np.zeros((0, 2), dtype=np.int64), z, z, z, z)

    @classmethod
    def concat(cls, sets: list[QuerySet]) -> QuerySet:
        sets = [s for s in sets if len(s)]
        if not sets:
            return cls.empty()
        return cls(*(np.concatenate([getattr(s, f) for s in sets])
                     for f in cls.__dataclass_fields__))

    def __len__(self) -> int:
        return len(self.source_frame)


def relative_depth_edges(depth, valid, threshold=0.05) -> np.ndarray:
    """Pixels whose 3x3 depth range exceeds a fraction of their own depth."""
    depth = np.where(valid, depth, np.nan).astype(np.float32)
    kernel = np.ones((3, 3), np.uint8)
    hi = cv2.dilate(np.where(np.isnan(depth), -np.inf, depth), kernel)
    lo = cv2.erode(np.where(np.isnan(depth), np.inf, depth), kernel)
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        return (hi - lo) / depth > threshold


def normal_edges(depth, valid, tol=25.0, max_view_angle=80.0) -> np.ndarray:
    """Surface-normal discontinuities supported by three consecutive pixels on each side."""
    valid = valid & np.isfinite(depth)
    h, w = depth.shape
    aspect = w / h
    span_x, span_y = aspect / (1 + aspect**2) ** 0.5, 1 / (1 + aspect**2) ** 0.5
    u = np.linspace(-span_x * (w - 1) / w, span_x * (w - 1) / w, w, dtype=np.float32)
    v = np.linspace(-span_y * (h - 1) / h, span_y * (h - 1) / h, h, dtype=np.float32)
    uv = np.stack(np.meshgrid(u, v, indexing="xy"), axis=-1)
    z = np.where(valid, depth, 1.0).astype(np.float32)
    points = np.concatenate([uv * z[..., None], z[..., None]], axis=-1)

    p = np.zeros((3, h + 2, w + 2), dtype=np.float32)
    p[:, 1:-1, 1:-1] = np.moveaxis(points, -1, 0)
    m = np.zeros((h + 2, w + 2), dtype=bool)
    m[1:-1, 1:-1] = valid
    center = p[:, 1:-1, 1:-1]
    neighbours = (
        (p[:, :-2, 1:-1] - center, m[:-2, 1:-1]),
        (p[:, 1:-1, :-2] - center, m[1:-1, :-2]),
        (p[:, 2:, 1:-1] - center, m[2:, 1:-1]),
        (p[:, 1:-1, 2:] - center, m[1:-1, 2:]),
    )
    cos_limit = np.cos(np.deg2rad(max_view_angle))
    ray_norm = np.where((r := np.sqrt((center * center).sum(0))) == 0, 1.0, r)
    total = np.zeros((3, h, w), dtype=np.float32)
    mask = np.zeros((h, w), dtype=bool)
    for (a, ma), (b, mb) in zip(neighbours, neighbours[1:] + neighbours[:1]):
        n = np.cross(a, b, axis=0)
        n /= np.sqrt((n * n).sum(0)) + 1e-12
        ok = ma & mb & valid & (np.abs((n * center).sum(0)) / ray_norm > cos_limit)
        total += n * ok
        mask |= ok
    total /= np.sqrt((total * total).sum(0)) + 1e-12
    normals = np.where(mask, total, 0).transpose(1, 2, 0)
    mask &= np.isfinite(normals).all(-1)

    cos_tol = np.cos(np.deg2rad(tol))
    edge = np.zeros_like(mask)
    for axis in (1, 0):
        n, m_ax, e = (np.swapaxes(a, axis, 1) for a in (normals, mask, edge))
        if m_ax.shape[1] < 6:
            continue
        window = np.lib.stride_tricks.sliding_window_view(m_ax, 6, axis=1).all(-1)
        change = (
            window
            & ((n[:, 2:-3] * n[:, 3:-2]).sum(-1) < cos_tol)
            & ((n[:, :-5] * n[:, 5:]).sum(-1) < cos_tol)
        )
        e[:, 2:-3] |= change
        e[:, 3:-2] |= change
    return edge


def sample_queries(
    sample: Sample,
    profile: dict,
    queries_per_frame: int,
    rng: np.random.Generator,
    *,
    same_time_reference_ratio: float = 0.4,
) -> QuerySet:
    same_time_ratio = profile.get("same_time_reference_ratio", same_time_reference_ratio)
    valid_frames = sample.valid.reshape(len(sample.valid), -1).any(axis=1)
    if not valid_frames.any() and sample.track_validity is not None:
        valid_frames = sample.track_validity.any(axis=1)
    budget = queries_per_frame * len(sample.valid)
    if profile["kind"] == "dynamic":
        return _sample_dynamic(sample, profile, budget, valid_frames, same_time_ratio, rng)

    sets = [
        QuerySet.from_pixels(_sample_geometry(sample.depth[f], valid, valid, queries_per_frame, rng), f)
        for f, valid in enumerate(sample.valid)
    ]
    queries = QuerySet.concat(sets)
    if profile["kind"] == "no_tracks":
        _assign_references(queries, valid_frames, same_time_ratio, rng)
        return queries
    queries.target_frame = rng.choice(np.flatnonzero(valid_frames), len(queries))
    _assign_references(queries, valid_frames, 0.0, rng)
    same = rng.choice(len(queries), round(same_time_ratio * len(queries)), replace=False)
    queries.target_frame[same] = queries.reference_frame[same] = queries.source_frame[same]
    return queries


def _sample_dynamic(sample, profile, budget, valid_frames, same_time_ratio, rng) -> QuerySet:
    requested = round(budget * profile["tracks"])
    tracks = _track_queries(sample, requested, valid_frames, same_time_ratio, rng)
    rest = budget - (len(tracks) if profile.get("backfill_tracks", False) else requested)
    if rest == 0:
        return tracks
    sets = []
    static_cross_time = profile.get("static_cross_time", 0.0)
    if static_cross_time and sample.semantic is not None:
        sets.append(_static_cross_time(sample, profile, round(rest * static_cross_time),
                                       valid_frames, same_time_ratio, rng))
        rest -= len(sets[-1])
    base, extra = divmod(rest, len(sample.valid))
    for frame in range(len(sample.valid)):
        count = base + (frame < extra)
        if not count:
            continue
        for yx, same_time in _dynamic_pixels(sample, frame, profile, count, rng):
            queries = QuerySet.from_pixels(yx, frame)
            if not same_time:
                queries.target_frame = rng.choice(np.flatnonzero(valid_frames), len(queries))
            _assign_references(queries, valid_frames, same_time_ratio, rng)
            sets.append(queries)
    return QuerySet.concat([*sets, tracks])


def _track_queries(sample, count, valid_frames, same_time_ratio, rng) -> QuerySet:
    if count == 0 or sample.tracks_xy is None or sample.track_validity is None:
        return QuerySet.empty()
    h, w = sample.image_size
    xy = sample.tracks_xy
    finite = np.isfinite(xy).all(-1)
    rounded = np.where(finite[..., None], np.round(np.nan_to_num(xy)), -1).astype(np.int64)
    inside = (
        finite
        & (rounded[..., 0] >= 0) & (rounded[..., 0] < w)
        & (rounded[..., 1] >= 0) & (rounded[..., 1] < h)
    )
    visible = inside if sample.track_visibility is None else (sample.track_visibility & inside)
    frame, track = np.nonzero(sample.track_validity & visible)
    if len(frame) == 0:
        return QuerySet.empty()
    pick = rng.integers(len(frame), size=count)
    frame, track = frame[pick], track[pick]
    target = _uniform_in_rows(sample.track_validity[:, track].T, rng)
    queries = QuerySet(rounded[frame, track, ::-1].copy(), frame, target, target.copy(), track)
    _assign_references(queries, valid_frames, same_time_ratio, rng)
    return queries


def _static_cross_time(sample, profile, count, valid_frames, same_time_ratio, rng) -> QuerySet:
    if count == 0 or valid_frames.sum() < 2:
        return QuerySet.empty()
    mask = sample.valid & np.isin(sample.semantic, profile.get("static_labels", ()))
    frame, y, x = np.nonzero(mask)
    if len(frame) == 0:
        return QuerySet.empty()
    pick = rng.choice(len(frame), min(count, len(frame)), replace=False)
    queries = QuerySet.from_pixels(np.stack([y[pick], x[pick]], -1), frame[pick])
    others = valid_frames[None, :] & (
        np.arange(len(valid_frames))[None, :] != queries.source_frame[:, None]
    )
    queries.target_frame = _uniform_in_rows(others, rng)
    _assign_references(queries, valid_frames, same_time_ratio, rng)
    return queries


def _assign_references(queries: QuerySet, valid_frames, same_time_ratio, rng) -> None:
    """Assign references to the target frame or another valid frame."""
    queries.reference_frame = queries.target_frame.copy()
    frames = np.arange(len(valid_frames))
    others = valid_frames[None, :] & (frames[None, :] != queries.target_frame[:, None])
    eligible = np.flatnonzero(others.any(axis=1))
    pick = rng.choice(
        eligible, min(round((1 - same_time_ratio) * len(queries)), len(eligible)), replace=False
    )
    if len(pick):
        queries.reference_frame[pick] = _uniform_in_rows(others[pick], rng)


def _distance(seeds: np.ndarray, precise: bool) -> np.ndarray:
    """Euclidean distance to the nearest seed (inf without seeds)."""
    if not seeds.any():
        return np.full(seeds.shape, np.inf, dtype=np.float32)
    mask = cv2.DIST_MASK_PRECISE if precise else 3
    return cv2.distanceTransform((~seeds).astype(np.uint8), cv2.DIST_L2, mask)


def _sample_pixels(mask, count, rng, weights=None) -> np.ndarray:
    """Sample distinct (row, column) pairs from the mask."""
    if not count:
        return np.empty((0, 2), dtype=np.int64)
    pixels = np.flatnonzero(mask)
    if len(pixels) > count:
        probabilities = None
        if weights is not None:
            probabilities = weights.ravel()[pixels].astype(np.float64)
            probabilities /= probabilities.sum()
        pixels = rng.choice(pixels, count, replace=False, p=probabilities)
    return np.column_stack(np.unravel_index(pixels, mask.shape))


def _sample_geometry(depth, valid, candidates, count, rng) -> np.ndarray:
    """Reserve 30% near geometry edges, then weight the remaining pixels by distance."""
    if not count or np.count_nonzero(candidates) <= count:
        return _sample_pixels(candidates, count, rng)
    edges = relative_depth_edges(depth, valid) | normal_edges(depth, valid)
    distance = _distance(edges, precise=False)
    weights = 1 + 10 * np.exp(-distance / 2)
    band = np.argwhere(candidates & (distance <= 3))
    reserved = min(round(0.3 * count), len(band))
    if not reserved:
        return _sample_pixels(candidates, count, rng, weights)
    chosen = band[rng.choice(len(band), reserved, replace=False)]
    remaining = candidates.copy()
    remaining[tuple(chosen.T)] = False
    return np.concatenate([chosen, _sample_pixels(remaining, count - reserved, rng, weights)])


def _dynamic_pixels(sample, frame, profile, count, rng):
    """Return source pixels grouped by whether their target must be the same frame."""
    valid = sample.valid[frame]
    background = geometry = valid
    boundary_yx = object_yx = np.empty((0, 2), dtype=np.int64)
    instances = sample.instance if profile.get("use_instances", True) else None
    if instances is not None:
        labels = instances[frame]
        background = valid & np.isin(labels, profile.get("background", (-1,)))
        objects = valid & (labels >= 0)
        cross = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
        bg_distance = _distance(background & cv2.dilate(objects.astype(np.uint8), cross).astype(bool),
                                precise=True)
        obj_distance = _distance(objects & cv2.dilate(background.astype(np.uint8), cross).astype(bool),
                                 precise=True)
        ring_weights = np.exp(-((bg_distance - 4.5) ** 2) / 8)
        object_weights = 1 + 2 * np.exp(-obj_distance / 2)
        boundary_yx = _sample_pixels(background & (bg_distance <= 9),
                                     round(count * profile.get("boundary", 0.0)), rng, ring_weights)
        object_yx = _sample_pixels(objects, round(count * profile.get("dynamic", 0.0)),
                                   rng, object_weights)
        geometry = background.copy()
        geometry[tuple(boundary_yx.T)] = False

    remaining = count - len(boundary_yx) - len(object_yx)
    if profile.get("geometry", "flat") == "real":
        geometry_yx = _sample_geometry(sample.depth[frame], background, geometry, remaining, rng)
    else:
        geometry_yx = _sample_pixels(geometry, remaining, rng)
    if instances is not None and len(geometry_yx) < remaining:
        objects[tuple(object_yx.T)] = False
        extra = _sample_pixels(objects, remaining - len(geometry_yx), rng, object_weights)
        object_yx = np.concatenate([object_yx, extra])

    same_time = profile.get("same_time", False)
    return ((boundary_yx, same_time), (object_yx, True), (geometry_yx, same_time))


def _uniform_in_rows(mask: np.ndarray, rng) -> np.ndarray:
    """Per row of a ``[N, S]`` mask, a uniform true column (inverse CDF)."""
    cumulative = np.cumsum(mask, axis=1)
    pick = np.floor(rng.random(len(mask)) * cumulative[:, -1]).astype(np.int64)
    return (cumulative > pick[:, None]).argmax(axis=1)
