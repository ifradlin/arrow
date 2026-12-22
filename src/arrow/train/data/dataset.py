"""Training batches determined by seed, rank and batch index, independent of worker order."""

from collections import OrderedDict
import logging
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import Dataset

from .queries import sample_queries
from .scene import DatasetSpec, SamplingError, Scene, sample_frames
from .targets import MIN_VALID_TARGETS, build_targets
from .transforms import InvalidSample, augment


class TrainDataset(Dataset):
    def __init__(self, datasets, root="data/train", seed=0, rank=0, images=24,
                 frames=(2, 24), max_side=504, aspect=(0.75, 3), queries_per_frame=1024,
                 same_time_reference_ratio=0.4):
        self.specs = [DatasetSpec(**s) for s in datasets]
        self.root = Path(root)
        self.scene_paths = []
        for spec in self.specs:
            index = self.root / spec.root / spec.index
            names = [line.strip() for line in index.read_text().splitlines() if line.strip()]
            if spec.exclude_scenes:
                names = [name for name in names if Path(name).name not in spec.exclude_scenes]
            if not names:
                raise ValueError(f"Empty scene index: {index}")
            self.scene_paths.append(names)
        weights = np.array([s.weight for s in self.specs], dtype=np.float64)
        self.probabilities = weights / weights.sum()
        self.seed, self.rank = seed, rank
        self.image_budget, self.frame_range = images, frames
        self.max_side, self.aspect_range = max_side, aspect
        self.queries_per_frame = queries_per_frame
        self.same_time_reference_ratio = same_time_reference_ratio
        self._scene_cache = OrderedDict()

    def batch_shape(self, batch_index):
        rng = np.random.default_rng([self.seed, batch_index])
        num_frames = int(rng.integers(self.frame_range[0], self.frame_range[1] + 1))
        ratio = rng.uniform(*self.aspect_range)
        h, w = ((self.max_side / ratio, self.max_side) if ratio >= 1
                else (self.max_side, self.max_side * ratio))
        h, w = (max(14, (round(v) + 7) // 14 * 14) for v in (h, w))
        return max(1, self.image_budget // num_frames), num_frames, (h, w)

    def __getitem__(self, batch_index):
        batch_size, num_frames, image_size = self.batch_shape(batch_index)
        samples = [
            self.sample(num_frames, image_size,
                        np.random.default_rng([self.seed, self.rank, batch_index, i]))
            for i in range(batch_size)
        ]
        return collate(samples, self.queries_per_frame * num_frames)

    def sample(self, num_frames, image_size, rng):
        for _ in range(100):
            dataset_index = int(rng.choice(len(self.specs), p=self.probabilities))
            scene_index = int(rng.integers(len(self.scene_paths[dataset_index])))
            key = (dataset_index, scene_index)
            spec = self.specs[dataset_index]
            path = self.root / spec.root / self.scene_paths[dataset_index][scene_index]
            if key not in self._scene_cache:
                self._scene_cache[key] = Scene(path, spec)
                if len(self._scene_cache) > 8:
                    self._scene_cache.popitem(last=False)
            self._scene_cache.move_to_end(key)
            scene = self._scene_cache[key]
            try:
                indices = sample_frames(scene, num_frames, rng)
                sample = augment(scene.load_frames(indices), image_size, rng)
                queries = sample_queries(
                    sample, scene.query_profile, self.queries_per_frame, rng,
                    same_time_reference_ratio=self.same_time_reference_ratio,
                )
                targets = build_targets(sample, queries, unsupervised=spec.unsupervised)
                if not any(mask.sum() >= MIN_VALID_TARGETS for name, mask in targets.items()
                           if name.endswith("_mask")):
                    raise InvalidSample("too few valid targets for any loss")
                return sample.images, queries, targets
            except (SamplingError, InvalidSample) as error:
                logging.getLogger(__name__).warning("Redrawing %s: %s", path, error)
        raise RuntimeError("Could not draw a usable sample after 100 attempts")


def collate(samples, budget):
    batch = len(samples)
    images = np.stack([images for images, _, _ in samples])
    query_mask = np.zeros((batch, budget), dtype=bool)
    xy = np.zeros((batch, budget, 2), dtype=np.float32)
    frames = {
        name: np.zeros((batch, budget), dtype=np.int64)
        for name in ("source_frame", "target_frame", "reference_frame")
    }
    supervision = {}
    for i, (_, queries, values) in enumerate(samples):
        n = len(queries)
        query_mask[i, :n] = True
        xy[i, :n] = queries.yx[:, ::-1]
        for name in frames:
            frames[name][i, :n] = getattr(queries, name)
        for name, value in values.items():
            if name not in supervision:
                supervision[name] = np.zeros((batch, budget, *value.shape[1:]), dtype=value.dtype)
            supervision[name][i, :n] = value
    return {
        "images": torch.from_numpy(images).permute(0, 1, 4, 2, 3).float().div_(255),
        "queries": {"xy": torch.from_numpy(xy),
                    **{k: torch.from_numpy(v) for k, v in frames.items()}},
        "targets": {"query_mask": torch.from_numpy(query_mask),
                    **{k: torch.from_numpy(v) for k, v in supervision.items()}},
    }
