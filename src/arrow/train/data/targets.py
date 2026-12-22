"""Reference-camera geometry and target-image supervision, with per-head masks."""

import numpy as np

from .queries import QuerySet
from .transforms import transform_points

MIN_VALID_TARGETS = 10


def build_targets(sample, queries: QuerySet, *, unsupervised=(), occlusion_rtol=0.05):
    n = len(queries)
    h, w = sample.image_size
    src, tgt, ref = queries.source_frame, queries.target_frame, queries.reference_frame
    track = queries.track_ids
    y, x = queries.yx[:, 0], queries.yx[:, 1]
    on_track = track >= 0
    tr = track[on_track]

    X_t = sample.points_world[src, y, x].astype(np.float64)
    valid_t = sample.valid[src, y, x].copy()
    X_s, valid_s = X_t.copy(), valid_t.copy()
    if on_track.any():
        X_t[on_track] = sample.tracks_world[tgt[on_track], tr]
        valid_t[on_track] = sample.track_validity[tgt[on_track], tr]
        X_s[on_track] = sample.tracks_world[src[on_track], tr]
        valid_s[on_track] = sample.track_validity[src[on_track], tr]

    world_to_cam = np.linalg.inv(sample.poses.astype(np.float64))
    points = transform_points(world_to_cam[ref], X_t)
    points_mask = valid_t & np.isfinite(points).all(-1)

    in_target = transform_points(world_to_cam[tgt], X_t)
    K = sample.intrinsics[tgt].astype(np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        uv = np.stack([
            K[:, 0, 0] * in_target[:, 0] / in_target[:, 2] + K[:, 0, 2],
            K[:, 1, 1] * in_target[:, 1] / in_target[:, 2] + K[:, 1, 2],
        ], -1)
    projected = np.isfinite(uv).all(-1) & (in_target[:, 2] > 1e-6)
    if on_track.any() and sample.tracks_xy is not None:
        pixels = sample.tracks_xy[tgt[on_track], tr].astype(np.float64)
        uv[on_track] = (pixels + 0.5) / np.array([w, h], dtype=np.float64)
        projected[on_track] = np.isfinite(pixels).all(-1)
    inside = projected & (uv >= 0).all(-1) & (uv <= 1).all(-1)
    uv_mask = valid_t & inside

    pixel = np.round(uv * np.array([w, h], dtype=np.float64) - 0.5).clip(0, [w - 1, h - 1])
    xr, yr = np.nan_to_num(pixel).astype(np.int64).T

    visibility = np.zeros(n, dtype=bool)
    visibility_mask = np.zeros(n, dtype=bool)
    static = ~on_track
    if static.any():
        t, ys, xs = tgt[static], yr[static], xr[static]
        depth = sample.depth[t, ys, xs].astype(np.float64)
        known = inside[static] & sample.valid[t, ys, xs] & np.isfinite(depth)
        z = in_target[static, 2]
        close = np.abs(depth - z) <= occlusion_rtol * np.maximum(np.abs(z), 1e-3)
        visibility_mask[static] = valid_t[static] & projected[static] & (~inside[static] | known)
        visibility[static] = known & close
    if on_track.any() and sample.track_visibility is not None:
        visibility_mask[on_track] = valid_t[on_track] & projected[on_track]
        visibility[on_track] = (visibility_mask[on_track]
                                & sample.track_visibility[tgt[on_track], tr])

    normals = np.zeros((n, 3))
    normals_mask = np.zeros(n, dtype=bool)
    if sample.normals is not None:
        rotation = sample.poses[:, :3, :3].astype(np.float64)
        frame = np.where(on_track, tgt, src)
        sampled = sample.normals[frame, np.where(on_track, yr, y), np.where(on_track, xr, x)]
        normals = np.einsum("nji,njk,nk->ni", rotation[ref], rotation[frame], sampled)
        normals_mask = np.where(on_track, visibility & inside, points_mask) & np.isfinite(normals).all(-1)

    displacement = np.einsum("nij,nj->ni", world_to_cam[ref, :3, :3], X_t - X_s) / sample.scale
    displacement_mask = valid_t & valid_s & np.isfinite(displacement).all(-1)

    out = {
        "points": (points, points_mask),
        "uv": (uv, uv_mask),
        "visibility": (visibility, visibility_mask),
        "normals": (normals, normals_mask),
        "displacement": (displacement, displacement_mask),
    }
    result = {}
    for name, (value, mask) in out.items():
        if name in unsupervised:
            mask = np.zeros_like(mask)
        value = np.where(mask.reshape(mask.shape + (1,) * (value.ndim - 1)), value, 0)
        result[name] = value.astype(np.float32) if value.dtype != bool else value
        result[name + "_mask"] = mask
    return result
