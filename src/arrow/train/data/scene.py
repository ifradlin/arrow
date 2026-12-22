"""Prepared scene loading (scene_meta.json), field decoding, and frame sampling."""

from dataclasses import dataclass, field
from functools import cached_property
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from arrow.data.io import read_depth


class SamplingError(Exception):
    pass


@dataclass
class DatasetSpec:
    name: str
    root: str
    weight: float
    frames: dict
    queries: dict
    index: str = ".index.txt"
    timeline: str | None = None
    fields: dict = field(default_factory=dict)
    unsupervised: tuple[str, ...] = ()
    exclude_scenes: tuple[str, ...] = ()


def read_field(path, file_format, *, rgb=False):
    if file_format == "npy":
        return np.load(path, mmap_mode="r", allow_pickle=False)
    if file_format == "depth_moge":
        return read_depth(path)
    if file_format == "normal_moge":
        encoded = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        if encoded is None:
            raise OSError(f"Cannot read normal image: {path}")
        encoded = encoded[..., ::-1]
        normal = (encoded.astype(np.float32) / 65535 - 0.5) * np.array(
            [2, -2, -2], dtype=np.float32
        )
        normal /= np.linalg.norm(normal, axis=-1, keepdims=True) + 1e-12
        normal[(encoded == 0).all(-1)] = np.nan
        return normal
    with Image.open(path) as image:
        if file_format == "image":
            if rgb or image.mode == "RGBA":
                image = image.convert("RGB")
            return np.array(image)
        if file_format == "segmentation_moge":
            return np.array(image).astype(np.int16)
    raise ValueError(f"Unsupported training format {file_format!r}: {path}")


class Scene:
    def __init__(self, path, spec: DatasetSpec):
        self.path, self.spec = Path(path), spec
        metadata = json.loads((self.path / "scene_meta.json").read_text())
        if metadata["camera_convention"] != {"coordinates": "RDF", "space": "cam2world"}:
            raise ValueError(f"Expected RDF camera-to-world poses: {self.path}")
        profile = spec.queries
        if profile["kind"] == "pointodyssey":
            attrs = metadata["metadata"]["scene_attributes"]
            name = ("moving_background"
                    if "moving_background_objects" in (attrs.get("outstanding") or [])
                    else attrs["background"])
            profile = {"kind": "dynamic", **profile["profiles"][name]}
        self.query_profile = profile
        specs = metadata.get("data_specs", {})
        self.covisibility_spec = specs.get("static", {}).get("covisibility")
        self.defaults = specs.get("entities", {}).get("camera", {})

        fields = ["image", "depth", "pose", "normal"]
        if profile["kind"] == "dynamic":
            fields.extend(("point_tracks_3d", "point_tracks_2d",
                           "valid_points_mask", "visible_points_mask"))
            if profile.get("use_instances", True):
                fields.append("instance")
            if profile.get("static_cross_time"):
                fields.append("semantic")
        self.fields = {name: spec.fields.get(name, name) for name in fields}
        self.fields["intrinsics"] = "params"

        cameras = {k: v for k, v in metadata["entities"].items() if v["type"] == "camera"}
        events = metadata["events"]
        if spec.timeline:
            events = sorted((e for e in events if spec.timeline in e.get("index", {})),
                            key=lambda e: e["index"][spec.timeline])
        else:
            events = sorted(events, key=lambda e: e["id"])
        self.frames, times, camera_ids = [], [], []
        for event in events:
            for camera in sorted(cameras.keys() & event["entities"].keys()):
                self.frames.append((cameras[camera], event["entities"][camera]))
                camera_ids.append(camera)
                times.append(event["index"][spec.timeline] if spec.timeline else event["id"])
        self.cameras, self.times = np.asarray(camera_ids), np.asarray(times)

    def __len__(self):
        return len(self.frames)

    @cached_property
    def covisibility(self):
        if self.covisibility_spec is None:
            return None
        rows = np.array([event.get("covisibility_id", entity.get("covisibility_id", -1))
                         for entity, event in self.frames], dtype=np.intp)
        if (rows < 0).any():
            return None
        matrix = self._read_array(self.covisibility_spec, {}, rgb=False)
        return matrix[np.ix_(rows, rows)].astype(np.float32) / 65535

    def load_frames(self, indices):
        cache, frames = {}, []
        for index in indices:
            entity, event = self.frames[index]
            frame = {}
            for name, source in self.fields.items():
                if source not in entity and source not in event:
                    continue
                if source not in self.defaults:
                    frame[name] = event.get(source, entity.get(source))
                    continue
                # Entity defaults and then the event override the shared file descriptor.
                ref = self.defaults[source].copy()
                for override in (entity.get(source), event.get(source)):
                    if override is not None:
                        ref.update({"path": override} if isinstance(override, str) else override)
                frame[name] = self._read_array(ref, cache, rgb=name == "image")
            params = frame["intrinsics"]
            if isinstance(params, dict):
                fx = params.get("fx", params.get("fl_x", params.get("f")))
                fy = params.get("fy", params.get("fl_y", fx))
                frame["intrinsics"] = np.array([
                    [fx, 0, params.get("cx", 0.5)],
                    [0, fy, params.get("cy", 0.5)],
                    [0, 0, 1],
                ], dtype=np.float32)
            else:
                frame["intrinsics"] = np.asarray(params, dtype=np.float32)
            frames.append(frame)
        return frames

    def _read_array(self, ref, cache, *, rgb):
        key = (ref["path"], ref["format"], rgb)
        if key not in cache:
            cache[key] = read_field(self.path / ref["path"], ref["format"], rgb=rgb)
        array = cache[key]
        if slices := ref.get("slice"):
            return array[tuple(slices.get(str(i), slice(None)) for i in range(array.ndim))]
        return array


def _local_window(ordered, n, window, rng):
    if len(ordered) < n:
        raise SamplingError(f"{len(ordered)} frames < {n}")
    size = min(len(ordered), int(rng.integers(window[0], window[1] + 1)) * n)
    start = int(rng.integers(len(ordered) - size + 1))
    return ordered[start + np.sort(rng.choice(size, n, replace=False))]


def sample_frames(scene: Scene, n: int, rng: np.random.Generator) -> np.ndarray:
    policy = scene.spec.frames
    mode = policy["mode"]
    if len(scene) < n:
        raise SamplingError(f"{len(scene)} frames < {n}")
    if mode == "random":
        return rng.choice(len(scene), n, replace=False)
    if mode == "local":
        return _local_window(np.arange(len(scene)), n, policy["window"], rng)
    if mode == "covisibility":
        covisibility = scene.covisibility
        if covisibility is None:
            return _local_window(np.arange(len(scene)), n, (2, 2), rng)
        scores = 0.5 * (covisibility + covisibility.T)
        scores = np.where(scores >= policy.get("threshold", 0.2), scores, 0)
        np.fill_diagonal(scores, 0)
        for _ in range(4):
            chosen = [int(rng.integers(len(scene)))]
            weights = scores[chosen[0]].copy()
            while len(chosen) < n:
                weights[chosen] = 0
                total = weights.sum()
                if total <= 0:
                    break
                chosen.append(int(rng.choice(len(scene), p=weights / total)))
                weights += scores[chosen[-1]]
            if len(chosen) == n:
                return np.array(chosen)
        raise SamplingError(f"No covisible group of {n} frames")
    if mode != "multiview":
        raise ValueError(f"Unknown frame sampler: {mode}")
    if rng.random() < policy["single_camera_ratio"]:
        cameras = np.unique(scene.cameras)
        probabilities = None
        if (weights := policy.get("camera_weights")) is not None:
            probabilities = np.array([weights.get(c, 0) for c in cameras], dtype=float)
            probabilities /= probabilities.sum()
        camera = rng.choice(cameras, p=probabilities)
        return _local_window(np.flatnonzero(scene.cameras == camera), n, policy["local_window"], rng)
    times = np.unique(scene.times)
    if len(times) < n:
        raise SamplingError(f"{len(times)} timestamps < {n}")
    lo, hi = policy["window"]
    size = min(len(times), int(rng.integers(lo, hi + 1)) * n)
    start = int(rng.integers(len(times) - size + 1))
    pool = np.flatnonzero((scene.times >= times[start]) & (scene.times <= times[start + size - 1]))
    return np.sort(rng.choice(pool, n, replace=False))
