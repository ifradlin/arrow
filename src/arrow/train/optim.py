"""ARROW's layer decay, bias/norm exclusions, and frozen/warmup/cosine schedule."""

from functools import partial
import math

import torch


def build_parameter_groups(model, lr=1e-4, weight_decay=0.03, decoder_weight_decay=None,
                           encoder_lr_factor=0.5, layer_decay=0.96, frozen_steps=4000):
    decoder_wd = weight_decay if decoder_weight_decay is None else decoder_weight_decay
    groups = {}
    last_layer = len(model.encoder.blocks) - 1
    for name, parameter in model.named_parameters():
        if name.startswith("encoder."):
            layer = (int(name.split(".")[2]) if name.startswith("encoder.blocks.")
                     else last_layer if name.startswith("encoder.norm.") else 0)
            group_name = f"encoder_{layer}"
            group_lr = lr * encoder_lr_factor * layer_decay ** (last_layer - layer)
            group_wd = weight_decay
            group_frozen_steps = frozen_steps
        elif name.startswith("heads."):
            group_name, group_lr, group_wd, group_frozen_steps = "heads", lr, weight_decay, 0
        else:
            group_name, group_lr, group_wd, group_frozen_steps = "decoder", lr, decoder_wd, 0
        decay = 0.0 if (parameter.ndim <= 1 or name.endswith(".bias")) else group_wd
        if decay == 0.0:
            group_name += "/no_decay"
        if group_name not in groups:
            groups[group_name] = {"name": group_name, "params": [], "lr": group_lr,
                                  "weight_decay": decay, "frozen_steps": group_frozen_steps}
        groups[group_name]["params"].append(parameter)
    return list(groups.values())


def warmup_cosine(step, *, total_steps, frozen_steps, warmup_steps, min_lr_ratio):
    if step < frozen_steps or step >= total_steps:
        return 0.0
    step -= frozen_steps
    if step < warmup_steps:
        return step / warmup_steps
    t = (step - warmup_steps) / max(1, total_steps - frozen_steps - warmup_steps - 1)
    return min_lr_ratio + (1 - min_lr_ratio) * 0.5 * (1 + math.cos(math.pi * t))


def build_scheduler(optimizer, total_steps, warmup_steps=1500, min_lr_ratio=0.01):
    return torch.optim.lr_scheduler.LambdaLR(
        optimizer,
        [partial(warmup_cosine, total_steps=total_steps, frozen_steps=g["frozen_steps"],
                 warmup_steps=warmup_steps, min_lr_ratio=min_lr_ratio)
         for g in optimizer.param_groups],
    )
