"""Train: python -m arrow.train --config configs/train/arrow.py --workspace workspace/run."""

import argparse
from datetime import timedelta
import logging
import os
from pathlib import Path

import cfgx
import cv2
import torch
import torch.distributed as dist

from .trainer import Trainer


def resolve_config(workspace, configs, overrides) -> dict:
    saved = workspace / "config.py"
    if not configs:
        if overrides:
            raise ValueError("Resume uses the saved configuration; overrides require --config")
        return cfgx.load(saved)
    config = cfgx.load(*configs, overrides=overrides)
    if saved.exists() and cfgx.load(saved) != config:
        raise ValueError(f"Configuration differs from {saved}; use a new workspace")
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", nargs="+", default=[])
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--overrides", "-o", nargs="*", action="extend", default=[])
    parser.add_argument("--device", default="cuda")
    args = parser.parse_args()
    config = resolve_config(args.workspace, args.config, args.overrides)
    device = torch.device(args.device)
    distributed = int(os.environ.get("WORLD_SIZE", "1")) > 1
    if device.type == "cuda":
        device = torch.device(
            "cuda", int(os.environ["LOCAL_RANK"]) if distributed else device.index or 0
        )
        torch.cuda.set_device(device)
    if distributed:
        timeout = timedelta(hours=1)
        if device.type == "cuda":
            dist.init_process_group("nccl", device_id=device, timeout=timeout)
        else:
            dist.init_process_group("gloo", timeout=timeout)
    try:
        rank = dist.get_rank() if distributed else 0
        torch.set_num_threads(min(8, torch.get_num_threads()))
        cv2.setNumThreads(1)
        torch.set_float32_matmul_precision(config["float32_matmul_precision"])
        if rank == 0:
            args.workspace.mkdir(parents=True, exist_ok=True)
            saved = args.workspace / "config.py"
            if not saved.exists():
                saved.write_text(cfgx.dumps(config))
        if distributed:
            dist.barrier()
        logging.basicConfig(
            level=logging.INFO if rank == 0 else logging.WARNING,
            format=f"%(asctime)s [rank {rank}] %(levelname)s %(message)s",
            handlers=[
                logging.StreamHandler(),
                logging.FileHandler(args.workspace / f"train.{rank}.log"),
            ],
        )
        data = config["data"]
        logging.info("Training %d steps, %d images/rank, %d queries/frame",
                     config["steps"], data["images"], data["queries_per_frame"])
        logging.info("Dataset weights: %s", ", ".join(f"{s['name']}={s['weight']:g}"
                                                      for s in data["datasets"]))
        Trainer(config, args.workspace, device).train()
    finally:
        if distributed:
            dist.destroy_process_group()


if __name__ == "__main__":
    main()
