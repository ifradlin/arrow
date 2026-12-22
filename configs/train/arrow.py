"""Final ARROW training recipe"""

from cfgx import compose, include

config = (
    include("../arrow.py"),
    {
        "model": {"encoder": {"gradient_ckpt": "local"}, "decoder": {"gradient_ckpt": False}},
        "steps": 200_000,
        "seed": 0,
        "grad_clip": 20.0,
        "gradient_accumulation_steps": 1,
        "float32_matmul_precision": "high",
        "losses": {
            "points": 1.0,
            "point_confidence": 0.2,
            "uv": 0.1,
            "visibility": 0.1,
            "normals": 0.5,
            "displacement": 0.1,
        },
        "optim": {
            "lr": 1e-4 * 2**0.5,
            "weight_decay": 0.03,
            "decoder_weight_decay": 0.003,
            "encoder_lr_factor": 0.5 / 2**0.5,
            "layer_decay": 0.96,
            "frozen_steps": 4000,
        },
        "schedule": {"warmup_steps": 1000, "min_lr_ratio": 1e-6 / (1e-4 * 2**0.5)},
        "ema": {"decay": 0.9999, "warmup": 60_000},
        "checkpointing": {"interval": 4000, "keep_interval": 40_000},
        "log_interval": 10,
        "wandb": None,
        "workers": 4,
        "data": compose(
            include("datasets.py"),
            {
                "root": "data/train",
                "images": 24,
                "frames": [2, 24],
                "max_side": 504,
                "aspect": [0.75, 3.0],
                "queries_per_frame": 1024,
                "same_time_reference_ratio": 0.4,
            },
        ),
        "validation": include("validation.py"),
    },
)
