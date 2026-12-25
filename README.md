<h1 align="center">
  <picture><img src="assets/spacer.svg" width="40" height="29" alt="" /></picture>
  ARROW
  <picture><img src="assets/arrow-icon.png" width="40" height="29" alt="" /></picture>
</h1>

<h3 align="center">Arbitrary Reconstruction and Tracking<br />of 4D Observations in the Wild</h3>

<p align="center">
  <a href="https://ifradlin.github.io">Ilya&nbsp;Fradlin</a> &nbsp;&nbsp;
  <a href="https://github.com/Schmiddo">Christian&nbsp;Schmidt</a> &nbsp;&nbsp;
  <a href="https://github.com/jenspiek">Jens&nbsp;Piekenbrinck</a><br />
  <a href="https://karimknaebel.com">Karim&nbsp;Knaebel</a> &nbsp;&nbsp;
  <a href="https://gonzalomartingarcia.com/">Gonzalo&nbsp;Martin&nbsp;Garcia</a> &nbsp;&nbsp;
  <a href="https://scholar.google.com/citations?user=ZcULDB0AAAAJ">Bastian&nbsp;Leibe</a>
</p>

<p align="center">RWTH Aachen University</p>

<p align="center"><strong>ICLR 2027</strong></p>

<p align="center">
  <a href="https://arxiv.org/abs/2610.01314"><img src="https://img.shields.io/badge/arXiv-2610.01314-b31b1b?style=flat" alt="arXiv: 2610.01314" /></a>
  <a href="https://ifradlin.github.io/arrow/"><img src="https://img.shields.io/badge/Project-Page-e77732?style=flat" alt="Project page" /></a>
  <a href="https://huggingface.co/spaces/ifradlin/arrow-4d-reconstruction"><img src="https://img.shields.io/badge/Hugging_Face-Demo-ffd21e?style=flat" alt="Demo" /></a>
  <a href="#citation"><img src="https://img.shields.io/badge/BibTeX-Citation-4b5563?style=flat" alt="BibTeX citation" /></a>
</p>

<p align="center">
  <img src="assets/teaser.jpg" width="100%" alt="ARROW results on multi-view 3D reconstruction, 3D point tracking, and multi-view 3D tracking." /><br />
  <picture><img src="assets/teaser-labels.svg" width="100%" alt="Left: Multi-view 3D reconstruction. Center: 3D tracking. Right: Multi-view 3D tracking." /></picture>
</p>

## Updates

- **2026-12-25:** A preliminary version of the [training code](https://github.com/ifradlin/arrow/tree/training) is released. We will merge into `main` once the final reproduction run is done.
- **2026-12-16:** ARROW is accepted to **ICLR 2027**!
- **2026-11-03:** [Evaluation code](docs/EVAL.md) is released.
- **2026-10-12:** Inference code, pretrained weights, and an interactive viewer are released.
- **2026-10-01:** Our [paper](https://arxiv.org/abs/2610.01314) is available on arXiv.

## Overview

**ARROW** is a feed-forward model that unifies **3D reconstruction and 3D point tracking from arbitrary image sets**. It combines the flexible point-query decoding of [D4RT](https://d4rt-paper.github.io/) with support for arbitrary observations across viewpoints and capture times. This enables reconstruction and tracking from moving-camera videos, multiple video streams, and unordered photo collections.

ARROW achieves state-of-the-art 3D tracking on WorldTrack and TAPVid-3D and outperforms dedicated multi-view trackers on an adapted **RGB-only MVTracker benchmark**, remaining competitive on 3D reconstruction tasks.

Visit the [project page](https://ifradlin.github.io/arrow/) for interactive examples and results.

## Installation

Clone the repository and install with [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/ifradlin/arrow.git
cd arrow
uv sync
```

This installs ARROW into `.venv` in editable mode.
On Linux and Windows, `uv sync` installs PyTorch built for CUDA 13.0 (needs a recent NVIDIA driver).
On macOS it uses Apple Silicon GPUs (MPS).
ARROW picks CUDA, MPS, or CPU automatically. To choose a device, pass `--device cpu`
(or `cuda:1`, `mps`) to `arrow infer` or `arrow-viewer`, or `device=` to `ARROW.from_pretrained()`.

For the [interactive viewer](#viewer), add `--extra viewer`; for development
(tests, linting, type checking), add `--group dev`.

## Viewer

Run inference and view 3D reconstructions, point tracks, depth, and camera
poses directly in the interactive viewer:

```bash
uv sync --extra viewer
uv run arrow-viewer
```

Open **http://127.0.0.1:7860** to select input images or videos, choose tasks, and
adjust run parameters such as frame selection and query spacing. Run inference
and visualize the results directly in the viewer. See the [viewer guide](docs/VIEWER.md)
for input selection, run controls, layers, coloring, and filters.

## Usage

Alternatively, track points from the CLI and use the viewer to visualize the saved
predictions. This example takes every third video frame and uses the remaining
defaults from [configs/inference.py](configs/inference.py):

```bash
uv run arrow infer assets/videos/railway.mp4 --stride 3 --output workspace/results/railway.npz
```

The command saves `workspace/results/railway.npz` with the prepared input images, every
query (pixel, source, target, and reference frame), its predictions (3D points,
confidence, visibility, normals, ...), and metadata describing the frames and
tasks. View the saved results in the viewer:

```bash
uv run arrow-viewer --scene workspace/results/railway.npz
```

This opens the saved predictions as a scene at **http://127.0.0.1:7860**.
See [all options](docs/INFERENCE.md#command-line-and-configuration) for other tasks,
grid spacing, and frame selection.

The same run from Python:

```python
from arrow import ARROW
from arrow.infer import infer, load_input

model = ARROW.from_pretrained("ifradlin/arrow", device="auto")
observations = load_input("assets/videos/railway.mp4", stride=3)
result, encoded = infer(model, observations)
```

Weights download on first use. A local model directory also works; pass it to
`from_pretrained()` or use `--checkpoint /path/to/model`.
See [inference examples](docs/INFERENCE.md) for selected-point tracking,
multi-view input, poses, and saved predictions.

## Code structure

```text
src/arrow/
├── models/              # Encoder and query decoder
├── infer/               # Input loading and inference
├── tasks/               # Reconstruction, tracking and pose queries
├── eval/
│   ├── preprocess/      # Dataset preparation
│   ├── dataset.py       # Shared evaluation data loading
│   ├── metrics/         # Numerical scoring and reductions
│   └── tasks/           # Evaluation protocols
└── viewer/              # Interactive viewer
configs/                 # Model, inference and evaluation settings
docs/                    # Usage and dataset guides
assets/                  # Example inputs and figures
```

## Evaluation

**1. Prepare the datasets.** Follow the [download and preprocessing instructions](docs/EVAL.md#prepare-datasets).
The tracking evaluations use:

```text
data/eval/
├── worldtrack/          # ADT, DynamicReplica, PointOdyssey, PStudio
├── tapvid3d/            # ADT, DriveTrack, PStudio minival
└── mvtracker/           # Kubric, DexYCB, PStudio
```

**2. Run evaluation.** Weights download automatically from Hugging Face.

```bash
# WorldTrack
uv run python -m arrow.eval --config configs/eval/benchmarks/worldtrack.py

# TAPVid-3D: RGB-only camera and world protocols
uv run python -m arrow.eval --config configs/eval/benchmarks/tapvid3d_camera.py
uv run python -m arrow.eval --config configs/eval/benchmarks/tapvid3d_world.py

# MVTracker: RGB-only multi-view tracking
uv run python -m arrow.eval --config configs/eval/benchmarks/mvtracker.py
```

Results are saved to `workspace/results/<config-name>/summary.json` and `scenes.jsonl`.
See the [evaluation guide](docs/EVAL.md) for coverage, metrics, overrides and distributed runs.
Additional pose, video-depth and reconstruction protocols use the same shared evaluation tasks.

## Training

A preliminary version of the training code is available on the
[`training` branch](https://github.com/ifradlin/arrow/tree/training).
We will merge it into `main` once the final reproduction run is complete.

See the [training guide](https://github.com/ifradlin/arrow/blob/training/docs/TRAIN.md)
for instructions on preparing the data, starting a run, and resuming from a checkpoint.

## Citation

```bibtex
@inproceedings{fradlin2027arrow,
    title         = {{ARROW}: Arbitrary Reconstruction and Tracking of 4D Observations in the Wild},
    author        = {Fradlin, Ilya and Schmidt, Christian and Piekenbrinck, Jens and Knaebel, Karim and Martin Garcia, Gonzalo and Leibe, Bastian},
    booktitle     = {International Conference on Learning Representations (ICLR)},
    year          = 2027,
}
```

## License

See [LICENSE](LICENSE) for code and pretrained-weight terms. Weights are for
non-commercial use and are also subject to the linked Waymo terms.
