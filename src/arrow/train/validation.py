"""Periodic evaluation of the live or EMA model through arrow.eval."""

import json

import torch
import trainloop

from arrow.eval.interface import ARROWInterface
from arrow.eval.runner import evaluate
from arrow.utils.registry import build


class ValidationHook(trainloop.BaseHook):
    def __init__(self, benchmarks, interval=1000, sanity_scenes=2):
        self.benchmarks, self.interval, self.sanity_scenes = benchmarks, interval, sanity_scenes

    def on_before_train(self, trainer):
        if trainer.step == 0 and self.sanity_scenes:
            self.validate(trainer, max_scenes=self.sanity_scenes)

    def on_after_step(self, trainer):
        if trainer.step % self.interval == 0:
            self.validate(trainer)

    def validate(self, trainer, max_scenes=None):
        model = trainer.ema.model.module if trainer.ema is not None else trainer.unwrapped_model
        was_training = model.training
        results = {}
        model.eval()
        try:
            with torch.random.fork_rng(
                devices=[trainer.device] if trainer.device.type == "cuda" else []
            ):
                torch.manual_seed(0)
                for name, config in self.benchmarks.items():
                    spec = {**config["dataset"], "rank": trainer.rank,
                            "world_size": trainer.world_size}
                    if max_scenes is not None:
                        spec["max_scenes"] = max_scenes
                    interface = ARROWInterface(
                        model=model, decode_chunk_size=config["interface"]["decode_chunk_size"],
                    )
                    summary, _ = evaluate(build(spec), build(config["task"]), interface, verbose=False)
                    if trainer.rank == 0:
                        results[name] = summary
        finally:
            model.train(was_training)
        if trainer.rank == 0:
            trainer.log_scalars({"val": {
                name: {subset: value["metrics"] for subset, value in summary["datasets"].items()}
                for name, summary in results.items()
            }})
            record = {
                "step": trainer.step,
                "weights": "ema" if trainer.ema is not None else "model",
                "sanity": max_scenes is not None,
                "benchmarks": results,
            }
            with (trainer.workspace / "validation.jsonl").open("a") as stream:
                stream.write(json.dumps(record, allow_nan=False) + "\n")
            for name, summary in results.items():
                for subset, scores in summary["datasets"].items():
                    metrics = ", ".join(f"{k}={v:.4g}" for k, v in scores["metrics"].items()
                                        if isinstance(v, (float, int)))
                    trainer.logger.info("Validation step %s, %s/%s (%d scenes): %s",
                                        trainer.step, name, subset, scores["num_scenes"], metrics)
        return results
