"""Perspective and photometric augmentation with consistent camera and track geometry."""

from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

FOV_RANGE = (0.8, 1.0)
SYNC_PROB = 0.5
COLOR_PROB = 0.7
JPEG_PROB = 0.4
BLUR_PROB = 0.4
MAX_DEPTH_RATIO = 1000.0
MIN_FINITE_DEPTH_FRACTION = 0.001
SCALE_RANGE = (1e-5, 1e5)


class InvalidSample(Exception):
    """The selected scene cannot supply this clip. Draw another one."""


@dataclass
class Sample:
    """Augmented observations; world coordinates use the first selected camera without rescaling."""

    images: np.ndarray  # [S, H, W, 3], uint8
    depth: np.ndarray  # Optical-axis depth; NaN where unknown
    valid: np.ndarray
    points_world: np.ndarray
    poses: np.ndarray  # Camera-to-world, right/down/forward axes
    intrinsics: np.ndarray  # Normalized to [0, 1]
    scale: float
    normals: np.ndarray | None = None  # Camera-frame normals
    instance: np.ndarray | None = None
    semantic: np.ndarray | None = None
    tracks_world: np.ndarray | None = None  # [S, P, 3], world coordinates
    tracks_xy: np.ndarray | None = None  # [S, P, 2], (x, y) with integer pixel centers
    track_validity: np.ndarray | None = None
    track_visibility: np.ndarray | None = None

    @property
    def image_size(self) -> tuple[int, int]:
        return self.images.shape[1:3]


def _uv_grid(height: int, width: int) -> np.ndarray:
    grid = np.stack(np.meshgrid(np.arange(width), np.arange(height)), -1).astype(np.float32)
    return (grid + 0.5) / np.array([width, height], dtype=np.float32)


def transform_points(T: np.ndarray, points: np.ndarray) -> np.ndarray:
    return np.einsum("...ij,...j->...i", T[..., :3, :3], points) + T[..., :3, 3]


def unproject(depth: np.ndarray, K: np.ndarray, pose: np.ndarray) -> np.ndarray:
    """``[S, H, W]`` depth -> ``[S, H, W, 3]`` world points (NaN where depth is)."""
    s, h, w = depth.shape
    uv = _uv_grid(h, w)
    x = (uv[None, ..., 0] - K[:, 0, 2, None, None]) / K[:, 0, 0, None, None]
    y = (uv[None, ..., 1] - K[:, 1, 2, None, None]) / K[:, 1, 1, None, None]
    cam = np.stack(np.broadcast_arrays(x, y, np.ones_like(x)), axis=-1) * depth[..., None]
    world = cam.reshape(s, h * w, 3) @ pose[:, :3, :3].transpose(0, 2, 1) + pose[:, None, :3, 3]
    return world.reshape(s, h, w, 3)


def project(points: np.ndarray, K: np.ndarray, pose: np.ndarray, size) -> np.ndarray:
    """Project world points to pixel centers; points behind the camera become NaN."""
    h, w = size
    cam = transform_points(np.linalg.inv(pose)[:, None], points)
    with np.errstate(divide="ignore", invalid="ignore"):
        u = K[:, None, 0, 0] * cam[..., 0] / cam[..., 2] + K[:, None, 0, 2]
        v = K[:, None, 1, 1] * cam[..., 1] / cam[..., 2] + K[:, None, 1, 2]
    pixels = np.stack([u, v], -1) * np.array([w, h], dtype=np.float32) - 0.5
    return np.where(cam[..., 2:] > 1e-6, pixels, np.nan).astype(np.float32)


def sample_perspective(intrinsics, aspect, rng, fov_range=FOV_RANGE):
    fov = 2 * np.arctan(0.5 / np.diag(intrinsics)[:2])
    limits = np.array(fov_range)[:, None] * fov
    limits = np.minimum(limits[:, 0], 2 * np.arctan(np.tan(limits[:, 1] / 2) * aspect))
    span_x = 2 * np.tan(rng.uniform(*limits) / 2)
    span_y = span_x / aspect

    direction = np.linalg.solve(intrinsics, np.array([0.5, 0.5, 1], dtype=np.float32))
    direction /= np.linalg.norm(direction)
    x, y, _ = np.cross(direction, np.array([0, 0, 1], dtype=np.float32))
    skew = np.array([[0, 0, y], [0, 0, -x], [-y, x, 0]], dtype=np.float32)
    rotation = np.eye(3, dtype=np.float32) + skew + skew @ skew / (1 + direction[2])

    corners = np.array([[0, 0, 1], [0, 1, 1], [1, 1, 1], [1, 0, 1]], dtype=np.float32)
    corners = corners @ np.linalg.inv(intrinsics).T @ rotation.T
    corners = corners[:, :2] / corners[:, 2:]
    # Intersect both target diagonals with the four source edges to keep the crop inside.
    diagonals = np.array([[aspect, 1], [aspect, -1]])
    for a, b in zip(np.roll(corners, 1, axis=0), corners):
        matrices = np.stack([diagonals, np.broadcast_to(a - b, diagonals.shape)], axis=-1)
        distance = np.linalg.solve(matrices, np.broadcast_to(a, (2, 2))[..., None])[..., 0, 0]
        intersection = distance[:, None] * diagonals
        span_x = min(span_x, 2 * np.abs(intersection[:, 0]).min())
        span_y = min(span_y, 2 * np.abs(intersection[:, 1]).min())
    return np.array([[1 / span_x, 0, 0.5], [0, 1 / span_y, 0.5], [0, 0, 1]], np.float32), rotation


def _pixel_transform(transform, source_size, target_size):
    sh, sw = source_size
    th, tw = target_size
    to_pixels = np.array([[tw, 0, -0.5], [0, th, -0.5], [0, 0, 1]], np.float32)
    from_pixels = np.array([[1 / sw, 0, 0.5 / sw], [0, 1 / sh, 0.5 / sh], [0, 0, 1]], np.float32)
    return to_pixels @ transform @ from_pixels


def resize_sparse(depth, size):
    """Nearest known sample within each destination pixel's source footprint."""
    h, w = depth.shape
    th, tw = size
    scale = np.array([w / tw, h / th], dtype=np.float32)
    centers = (np.stack(np.meshgrid(np.arange(tw), np.arange(th)), -1) + 0.5) * scale
    origin = np.round(centers - scale / 2).astype(int)
    best = np.full((th, tw), np.inf)
    result = np.full((th, tw), np.nan, dtype=np.float32)
    eps = np.finfo(np.float32).eps * max(h, w)
    for dy in range(int(np.ceil(scale[1]))):
        for dx in range(int(np.ceil(scale[0]))):
            xy = origin + [dx, dy]
            delta = xy + 0.5 - centers
            inside = ((xy >= 0) & (xy < [w, h])).all(-1)
            inside &= ((delta > -scale / 2 + eps) & (delta <= scale / 2 + eps)).all(-1)
            value = depth[xy[..., 1].clip(0, h - 1), xy[..., 0].clip(0, w - 1)]
            distance = np.square(delta).sum(-1)
            choose = inside & ~np.isnan(value) & (distance < best)
            result[choose], best[choose] = value[choose], distance[choose]
    return result


def warp_map(src, transform, size, interpolation="nearest", sparse=False, border=0.0):
    th, tw = size
    sh, sw = src.shape[:2]
    pixel = _pixel_transform(transform, (sh, sw), size)
    z = np.linalg.inv(pixel)[2] @ np.array([tw / 2, th / 2, 1], dtype=np.float32)
    sx, sy = z * np.linalg.norm(pixel[:2, :2], axis=0)
    if interpolation == "lanczos" and (sx < 0.8 or sy < 0.8):
        sh, sw = max(round(sh * sy * 1.25), 16), max(round(sw * sx * 1.25), 16)
        src = np.array(Image.fromarray(src).resize((sw, sh), Image.Resampling.LANCZOS))
    elif sparse and (sx < 1 or sy < 1):
        sh, sw = max(round(sh * sy), 16), max(round(sw * sx), 16)
        src = resize_sparse(src, (sh, sw))
    flags = {
        "nearest": cv2.INTER_NEAREST,
        "bilinear": cv2.INTER_LINEAR,
        "lanczos": cv2.INTER_LANCZOS4,
    }
    return cv2.warpPerspective(
        src,
        _pixel_transform(transform, (sh, sw), size),
        (tw, th),
        flags=flags[interpolation],
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(border,) * 4,
    )


def warp_depth(depth, transform, size):
    finite = np.isfinite(depth)
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        disparity = np.where(finite, 1.0 / np.where(finite, depth, 1.0), np.nan).astype(np.float32)
        total = cv2.boxFilter(np.where(finite, disparity, 0.0), -1, (5, 5),
                              normalize=False, borderType=cv2.BORDER_CONSTANT)
        count = cv2.boxFilter(finite.astype(np.float32), -1, (5, 5),
                              normalize=False, borderType=cv2.BORDER_CONSTANT)
        residual = (disparity - np.where(count > 0, total / count, np.nan)) / disparity
        kernel = np.ones((5, 5), np.uint8)
        edge = (cv2.dilate(np.where(np.isnan(residual), -np.inf, residual), kernel) > 0.01) & (
            cv2.erode(np.where(np.isnan(residual), np.inf, residual), kernel) < -0.01
        )
    bilinear_ok = warp_map((finite & ~edge).astype(np.float32), transform, size, "bilinear")
    nearest = warp_map(depth, transform, size, sparse=True, border=np.nan)
    # Zero non-finite disparity before bilinear warping so OpenCV's 0 * NaN does not bleed across borders/holes.
    safe_disp = np.where(finite, disparity, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        bilinear = 1.0 / warp_map(safe_disp, transform, size, "bilinear", border=0.0)
    warped = np.where((bilinear_ok == 1.0) & np.isfinite(bilinear), bilinear, nearest)
    h, w = size
    rays = np.concatenate([_uv_grid(h, w), np.ones((h, w, 1), np.float32)], axis=-1)
    return warped / (rays @ np.linalg.inv(transform)[2])


def warp_normal(normal, transform, R, size):
    normal = normal.astype(np.float32)
    valid = np.isfinite(normal).all(-1)
    valid_warped = warp_map(valid.astype(np.float32), transform, size, "bilinear")
    warped = warp_map(np.where(valid[..., None], normal, 0.0), transform, size, "bilinear") @ R.T
    return np.where(valid_warped[..., None] == 1.0, warped, np.nan).astype(np.float32)


def warp_pixels(points, transform, source_size, target_size):
    pixel = _pixel_transform(transform, source_size, target_size)
    with np.errstate(invalid="ignore", divide="ignore"):
        homogeneous = np.concatenate([points, np.ones_like(points[..., :1])], -1) @ pixel.T
        return homogeneous[..., :2] / homogeneous[..., 2:]


def _photometric(image, rng):
    if rng.random() < COLOR_PROB:
        b, c, s = rng.uniform(0.9, 1.1, size=3).astype(np.float32)
        hue, gamma = np.float32(rng.uniform(-0.01, 0.01)), np.float32(rng.uniform(0.9, 1.1))
        x = image.astype(np.float32) / 255.0 * b
        x = (x - x.mean()) * c + x.mean()
        gray = x @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
        x = np.clip((x - gray[..., None]) * s + gray[..., None], 0, 1)
        if hue:
            hsv = cv2.cvtColor(x, cv2.COLOR_RGB2HSV)
            hsv[..., 0] = (hsv[..., 0] + hue * 360.0) % 360.0
            x = cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB)
        image = (np.clip(x, 0, 1) ** gamma * 255.0 + 0.5).astype(np.uint8)
    if rng.random() < JPEG_PROB:
        quality = int(rng.integers(60, 100))
        ok, encoded = cv2.imencode(".jpg", image[..., ::-1], [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not ok:
            raise InvalidSample("JPEG augmentation encode failed")
        image = np.asarray(cv2.imdecode(encoded, cv2.IMREAD_COLOR))[..., ::-1].copy()
    if rng.random() < BLUR_PROB:
        ratio = rng.uniform(0.7, 1.0)
        interp = int(rng.choice([cv2.INTER_LINEAR_EXACT, cv2.INTER_CUBIC, cv2.INTER_LANCZOS4]))
        h, w = image.shape[:2]
        image = cv2.resize(
            image,
            (max(1, round(w * ratio)), max(1, round(h * ratio))),
            interpolation=cv2.INTER_AREA,
        )
        image = cv2.resize(image, (w, h), interpolation=interp)
    return image


def augment(frames: list[dict], size: tuple[int, int], rng: np.random.Generator) -> Sample:
    h, w = size
    shared = None
    if rng.random() < SYNC_PROB:
        narrowest = max(frames, key=lambda f: max(f["intrinsics"][0, 0], f["intrinsics"][1, 1]))
        shared = sample_perspective(narrowest["intrinsics"], w / h, rng)

    out = []
    for frame in frames:
        K = frame["intrinsics"]
        K_tgt, R = shared if shared is not None else sample_perspective(K, w / h, rng)
        transform = K_tgt @ R @ np.linalg.inv(K)
        item: dict[str, np.ndarray] = {"intrinsics": K_tgt.astype(np.float32)}
        image = frame["image"]
        item["images"] = _photometric(warp_map(image, transform, size, "lanczos"), rng)
        if "depth" in frame:
            depth = frame["depth"].astype(np.float32)
            depth = warp_depth(np.where(depth > 0, depth, np.nan), transform, size)
            with np.errstate(invalid="ignore"):
                known = np.isfinite(depth) & (depth > 0)
            if known.mean() < MIN_FINITE_DEPTH_FRACTION:
                raise InvalidSample("too few finite depth pixels")
            limit = np.quantile(depth[known], 0.01) * MAX_DEPTH_RATIO
            item["depth"] = np.where(known, np.clip(depth, 0, limit), np.nan).astype(np.float32)
        else:
            item["depth"] = np.full(size, np.nan, dtype=np.float32)
        if "normal" in frame:
            item["normal"] = warp_normal(frame["normal"], transform, R, size)
        if "instance" in frame:
            item["instance"] = warp_map(frame["instance"], transform, size, "nearest", border=-2)
        if "semantic" in frame:
            item["semantic"] = warp_map(frame["semantic"], transform, size, "nearest", border=-1)
        R4 = np.eye(4, dtype=np.float32)
        R4[:3, :3] = R
        item["pose"] = (frame["pose"].astype(np.float32) @ np.linalg.inv(R4)).astype(np.float32)
        if "point_tracks_3d" in frame:
            item["tracks_world"] = frame["point_tracks_3d"].astype(np.float32)
            valid = frame.get("valid_points_mask")
            item["track_validity"] = (
                np.isfinite(item["tracks_world"]).all(-1) if valid is None else valid.astype(bool)
            )
        if "visible_points_mask" in frame:
            item["track_visibility"] = frame["visible_points_mask"].astype(bool)
        if "point_tracks_2d" in frame:
            item["tracks_xy"] = warp_pixels(
                frame["point_tracks_2d"].astype(np.float32), transform, image.shape[:2], size
            ).astype(np.float32)
        out.append(item)

    if any("semantic" in f for f in out):
        for frame in out:
            frame.setdefault("semantic", np.full(size, -1, dtype=np.int32))
    if any("normal" in f for f in out):
        for frame in out:
            frame.setdefault("normal", np.full((*size, 3), np.nan, dtype=np.float32))
    data = {k: np.stack([f[k] for f in out]) for k in out[0] if all(k in f for f in out)}

    depth, K, pose = data["depth"], data["intrinsics"], data["pose"]
    valid = np.isfinite(depth)
    world = unproject(depth, K, pose)
    to_first = np.linalg.inv(pose[0])
    pose = to_first[None] @ pose
    world = world @ to_first[:3, :3].T.astype(np.float32) + to_first[:3, 3].astype(np.float32)
    tracks_world = data.get("tracks_world")
    if tracks_world is not None:
        tracks_world = tracks_world @ to_first[:3, :3].T + to_first[:3, 3]
    tracks_xy = data.get("tracks_xy")
    if tracks_world is not None and tracks_xy is None:
        tracks_xy = project(tracks_world, K, pose, (h, w))
    track_visibility = data.get("track_visibility")
    if track_visibility is not None and tracks_xy is not None:
        x, y = tracks_xy[..., 0], tracks_xy[..., 1]
        with np.errstate(invalid="ignore"):
            inside = (x >= -0.5) & (x <= w - 0.5) & (y >= -0.5) & (y <= h - 0.5)
        track_visibility = track_visibility & inside
    scale_points = world[valid]
    if not len(scale_points) and tracks_world is not None:
        scale_points = tracks_world[data["track_validity"] & np.isfinite(tracks_world).all(-1)]
    scale = float(np.linalg.norm(scale_points, axis=-1).mean()) if len(scale_points) else 0.0
    if not SCALE_RANGE[0] < scale < SCALE_RANGE[1]:
        raise InvalidSample(f"scale {scale}")
    return Sample(
        images=data["images"],
        depth=depth,
        valid=valid,
        points_world=world.astype(np.float32),
        poses=pose.astype(np.float32),
        intrinsics=K,
        scale=scale,
        normals=data.get("normal"),
        instance=data.get("instance"),
        semantic=data.get("semantic"),
        tracks_world=None if tracks_world is None else tracks_world.astype(np.float32),
        tracks_xy=tracks_xy,
        track_validity=data.get("track_validity"),
        track_visibility=track_visibility,
    )
