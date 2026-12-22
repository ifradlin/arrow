# Training ARROW

Run commands from the repository root. Install training dependencies with:

```bash
uv sync --extra train
```

## Train

The final recipe ([configs/train/arrow.py](../configs/train/arrow.py)) initializes the encoder from `depth-anything/DA3-GIANT-1.1`, freezes it for the first 4,000 steps while warming up the decoder and heads, and trains for 200,000 steps with AdamW, layer-wise LR decay, cosine schedule, local gradient checkpointing, and EMA. Each rank samples variable-length clips (2–24 frames, 24 images/rank, max side 504) with 1,024 queries per frame across the 19-dataset mixture in [configs/train/datasets.py](../configs/train/datasets.py).

Launch across GPUs with `torchrun`, or use `uv run python -m arrow.train` on a single GPU:

```bash
uv run torchrun --standalone --nproc-per-node=4 -m arrow.train \
  --config configs/train/arrow.py --workspace workspace/train/arrow \
  -o data.root=/path/to/prepared
```

Configs use [`cfgx`](https://github.com/karimknaebel/cfgx): `--config` composes one or more config files in order (`configs/train/arrow.py` includes the model, dataset mixture, and validation configs), and `-o`/`--overrides` applies dotted `key=value` layers on top (repeatable or space-separated). The resolved configuration is saved to `<workspace>/config.py` and checked on resume, so changing config or overrides requires a new workspace.

Common overrides (`-o`):
- **Skip online validation** (WorldTrack defaults to `data/eval/worldtrack`; see [docs/EVAL.md](EVAL.md#prepare-datasets)): `-o validation=None`
- **Enable Weights & Biases**: `-o wandb.project=arrow`
- **Short sanity run**: `-o steps=50`
- **Subset of datasets**: compose a smaller dataset config with `--config configs/train/arrow.py path/to/datasets.py`

The workspace also records per-step metrics (`train.jsonl`), validation scores (`validation.jsonl`), and checkpoints under `checkpoints/`.

## Resume and use checkpoints

Resume from `checkpoints/latest` using the same workspace and process count:

```bash
uv run torchrun --standalone --nproc-per-node=4 -m arrow.train --workspace workspace/train/arrow
```

Pass any step directory or `checkpoints/latest` directly to evaluation, inference, or `ARROW.from_pretrained()` (loads EMA weights when present; pass `model.pt` inside the step directory for raw weights):

```bash
# Evaluate a trained checkpoint (override output if the default directory exists)
uv run python -m arrow.eval --config configs/eval/benchmarks/worldtrack.py \
  -o interface.checkpoint=workspace/train/arrow/checkpoints/latest \
  -o output=workspace/results/worldtrack-trained

# Run inference
uv run arrow infer assets/videos/railway.mp4 \
  --checkpoint workspace/train/arrow/checkpoints/latest \
  --output workspace/results/railway.npz
```

Direct loading of `checkpoints/<step>` reads `<workspace>/config.py`; to export standalone weights that can be moved or shared:

```python
from arrow import ARROW

model = ARROW.from_pretrained("workspace/train/arrow/checkpoints/latest")
model.save_pretrained("weights/arrow-trained")  # standalone safetensors export
```

## Data preparation

Training expects raw datasets to be converted into the shared prepared format below (one folder per dataset under `data.root`, matching the directory names and index files in [configs/train/datasets.py](../configs/train/datasets.py)). As a worked example of preparing a training dataset, we include a complete converter for PointOdyssey ([pointodyssey.py](../src/arrow/train/preprocess/pointodyssey.py)); other datasets in the mixture must be prepared into the same format.

### Example: PointOdyssey

Download [PointOdyssey v1.2](https://pointodyssey.com/) and convert the train/val splits:

```bash
uv sync --extra train --extra preprocess
uv run python -m arrow.train.preprocess.pointodyssey \
  --root /path/to/pointodyssey_raw --output data/train/pointodyssey
```

This writes prepared scenes and `.train_val_track3d.txt`. Pass `--scene train/r0_new` to convert a single scene; already converted scenes are skipped.

### Prepared dataset format

```text
data/train/<dataset>/
├── <index>.txt                  # relative scene paths, one per line
└── <scene>/
    ├── scene_meta.json          # entities, events, data_specs, RDF cam2world poses
    ├── color/                   # RGB images
    ├── depth/                   # log16 PNGs (arrow.data.io.write_depth) or .npy
    ├── pose.npy                 # [F, 4, 4] camera-to-world matrices (right/down/forward)
    ├── normal/                  # optional camera-frame normals (normal_moge)
    └── point_tracks_3d.npy      # dynamic scenes: plus point_tracks_2d, valid/visible masks,
                                 # and optional instance / semantic masks
```

- **Coordinates & formats:** Depth, pose translations, and 3D tracks share one unit per scene; intrinsics are normalized (`u=(x+0.5)/W`, `v=(y+0.5)/H`). Supported field formats are `npy`, `image`, and—following the encoding conventions from [MoGe](https://github.com/microsoft/MoGe) - `depth_moge`, `normal_moge`, and `segmentation_moge`.
- **Scene types:** Static scenes need `image`, `depth`, `pose`, and `params` (plus optional `normal` and static `covisibility` matrix). Dynamic scenes additionally provide `point_tracks_3d`, `point_tracks_2d`, `valid_points_mask`, `visible_points_mask`, and optional `instance`/`semantic` masks. See [pointodyssey.py](../src/arrow/train/preprocess/pointodyssey.py) for an end-to-end example, [scene.py](../src/arrow/train/data/scene.py) for `scene_meta.json` resolution, and [queries.py](../src/arrow/train/data/queries.py) for query sampling profiles.
