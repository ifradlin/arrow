"""Training, EMA, logging, and resumable data iteration for ARROW."""

from copy import deepcopy
from itertools import count
import json
from pathlib import Path
import signal

import cv2
import torch
import torch.distributed as dist
from torch import nn
from torch.optim.swa_utils import AveragedModel, get_ema_multi_avg_fn
from torch.utils.data import DataLoader
import trainloop

from arrow import ARROW
from arrow.types import Queries
from .data.dataset import TrainDataset
from .losses import compute_losses
from .optim import build_parameter_groups, build_scheduler
from .validation import ValidationHook


def _init_worker(worker_id):
    cv2.setNumThreads(1)
    torch.set_num_threads(1)


class Trainer(trainloop.BaseTrainer):
    workspace: Path
    lr_scheduler: torch.optim.lr_scheduler.LambdaLR

    def __init__(self, config, workspace, device):
        super().__init__(
            max_steps=config["steps"],
            grad_clip=config["grad_clip"],
            max_non_finite_grad_retries=25,
            gradient_accumulation_steps=config["gradient_accumulation_steps"],
            workspace=workspace,
            device=device,
        )
        self.config = config
        self.rank = dist.get_rank() if dist.is_initialized() else 0
        self.world_size = dist.get_world_size() if dist.is_initialized() else 1
        self.batches_consumed = 0

    def build_data_loader(self):
        # Iteration begins after the checkpoint hook restores batches_consumed.
        dataset = TrainDataset(**self.config["data"], seed=self.config["seed"], rank=self.rank)
        workers = self.config["workers"]
        loader = DataLoader(
            dataset,
            batch_size=None,
            sampler=count(self.batches_consumed),
            num_workers=workers,
            pin_memory=self.device.type == "cuda",
            worker_init_fn=_init_worker,
            generator=torch.Generator().manual_seed(self.config["seed"]),
            multiprocessing_context="spawn" if workers else None,
        )
        for batch in loader:
            self.batches_consumed += 1
            yield batch

    def build_model(self):
        torch.manual_seed(self.config["seed"])
        config = {"model": deepcopy(self.config["model"])}
        if (self.workspace / "checkpoints/latest").is_dir():
            config["model"]["encoder"]["pretrained_path"] = None
        model = ARROW.from_config(config).to(self.device)
        if self.world_size > 1:
            model = nn.parallel.DistributedDataParallel(
                model, device_ids=[self.device] if self.device.type == "cuda" else None,
            )
        return model

    def build_optimizer(self):
        return torch.optim.AdamW(
            build_parameter_groups(self.unwrapped_model, **self.config["optim"]),
            fused=self.device.type == "cuda",
        )

    def build_lr_scheduler(self):
        return build_scheduler(self.optimizer, self.max_steps, **self.config["schedule"])

    def build_hooks(self):
        self.ema = EMAHook(**self.config["ema"]) if self.config["ema"] is not None else None
        hooks: list[trainloop.BaseHook] = [self.ema] if self.ema is not None else []
        hooks.append(trainloop.CheckpointingHook(**self.config["checkpointing"],
                                                 exit_signals=[signal.SIGUSR1]))
        if self.config["wandb"] is not None:
            hooks.append(trainloop.WandbHook(**({"tags": [], "config": self.config}
                                                | self.config["wandb"])))
        if self.config["validation"] is not None:
            hooks.append(ValidationHook(**self.config["validation"]))
        hooks.append(MetricsHook(self.config["log_interval"]))
        return hooks

    def forward(self, batch):
        images = batch["images"].to(self.device, non_blocking=True)
        queries = Queries(**{k: v.to(self.device, non_blocking=True)
                             for k, v in batch["queries"].items()})
        targets = {k: v.to(self.device, non_blocking=True) for k, v in batch["targets"].items()}
        loss, records = compute_losses(
            self.model(images, queries), targets, self.config["losses"]
        )
        return loss, {k: v.item() for k, v in records.items()}

    def state_dict(self):
        state = {
            "model": self.unwrapped_model.state_dict(),
            "training_state": {
                "step": self.step,
                "optimizer": self.optimizer.state_dict(),
                "lr_scheduler": self.lr_scheduler.state_dict(),
            },
        }
        for hook in self.hooks:
            hook.on_state_dict(self, state)
        rng_state = {"cpu": torch.get_rng_state()}
        if self.device.type == "cuda":
            rng_state["cuda"] = torch.cuda.get_rng_state(self.device)
        rng_states: list[dict | None] = [rng_state]
        if self.world_size > 1:
            rng_states = [None] * self.world_size
            dist.all_gather_object(rng_states, rng_state)
        state["runtime"] = {
            "batches_consumed": self.batches_consumed,
            "world_size": self.world_size,
            "rng": rng_states,
        }
        return state

    def load_state_dict(self, state):
        runtime = state["runtime"]
        if runtime["world_size"] != self.world_size:
            raise ValueError("Resume requires the original world size")
        training_state = state["training_state"]
        self.step = training_state["step"]
        self.logger.info("Resuming from step %s", self.step)
        self.lr_scheduler.load_state_dict(training_state["lr_scheduler"])
        self.unwrapped_model.load_state_dict(state["model"])
        self.optimizer.load_state_dict(training_state["optimizer"])
        for hook in self.hooks:
            hook.on_load_state_dict(self, state)
        self.batches_consumed = runtime["batches_consumed"]
        rng_state = runtime["rng"][self.rank]
        torch.set_rng_state(rng_state["cpu"].cpu())
        if self.device.type == "cuda":
            torch.cuda.set_rng_state(rng_state["cuda"].cpu(), self.device)


class EMAHook(trainloop.BaseHook):
    def __init__(self, decay, warmup):
        self.decay, self.warmup = decay, warmup

    def on_before_train(self, trainer):
        self.model = AveragedModel(trainer.unwrapped_model, multi_avg_fn=self.update,
                                   use_buffers=True).eval()

    def update(self, averaged, current, updates):
        n = int(updates)
        decay = self.decay ** (self.warmup / (n + 1)) if n < self.warmup else self.decay
        get_ema_multi_avg_fn(decay)(averaged, current, updates)

    def on_after_step(self, trainer):
        self.model.update_parameters(trainer.unwrapped_model)

    def on_state_dict(self, trainer, state):
        state["ema"] = self.model.state_dict()

    def on_load_state_dict(self, trainer, state):
        self.model.load_state_dict(state["ema"])


class MetricsHook(trainloop.StatsHook):
    def __init__(self, interval):
        super().__init__(self.log, interval=interval, sync=True)

    def log(self, trainer, stats):
        metrics = {
            "loss": stats.loss,
            "step_seconds": stats.step_time,
            "data_seconds": stats.data_time,
            "gradient_retries": stats.non_finite_grad_retries,
            **{f"loss/{k}": float(v) for k, v in stats.records.items()},
            **{f"lr/{g['name']}": g["lr"] for g in stats.param_groups},
        }
        if stats.grad_norm is not None:
            metrics["grad_norm"] = stats.grad_norm
        trainer.log_scalars({"train": metrics})
        if trainer.rank == 0:
            with (trainer.workspace / "train.jsonl").open("a") as stream:
                stream.write(json.dumps({"step": trainer.step, **metrics}) + "\n")
            grad = f", grad {stats.grad_norm:.4f}" if stats.grad_norm is not None else ""
            trainer.logger.info(
                "Step %s/%s: loss %.4f%s, %.3fs",
                trainer.step, trainer.max_steps, metrics["loss"], grad, metrics["step_seconds"],
            )
