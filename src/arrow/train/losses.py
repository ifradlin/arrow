"""Per-head ARROW losses, consuming the public model's activated Predictions."""

from dataclasses import fields

import torch
import torch.nn.functional as F

from .data.targets import MIN_VALID_TARGETS


def normalize_points(points, valid):
    points = torch.where(valid[..., None], points, 0)
    mean = (points.norm(dim=-1).sum(1, keepdim=True)
            / valid.sum(1, keepdim=True).clamp_min(1)).clamp_min(1e-6)
    points = points / mean[..., None]
    return points.sign() * points.abs().log1p()


def masked_mean(values, mask, query_mask):
    mask = mask & query_mask
    count = mask.sum(1)
    mean = torch.where(mask, values, 0).sum(1) / count.clamp_min(1)
    return torch.where(count >= MIN_VALID_TARGETS, mean, 0)


def points_loss(predictions, targets):
    valid = targets["query_mask"] & targets["points_mask"]
    error = (
        normalize_points(predictions.points.float(), valid)
        - normalize_points(targets["points"].float(), valid)
    ).abs().sum(-1)
    return masked_mean(error * predictions.point_confidence.float(), valid, targets["query_mask"])


def point_confidence_loss(predictions, targets):
    return masked_mean(
        -predictions.point_confidence.float().log(), targets["points_mask"], targets["query_mask"]
    )


def uv_loss(predictions, targets):
    return masked_mean(
        (predictions.uv.float() - targets["uv"].float()).abs().sum(-1),
        targets["uv_mask"],
        targets["query_mask"],
    )


def visibility_loss(predictions, targets):
    return masked_mean(
        F.binary_cross_entropy_with_logits(
            predictions.visibility_logits.float(), targets["visibility"].float(), reduction="none"
        ),
        targets["visibility_mask"],
        targets["query_mask"],
    )


def normals_loss(predictions, targets):
    return masked_mean(
        1 - (predictions.normals.float()
             * F.normalize(targets["normals"].float(), dim=-1, eps=1e-6)).sum(-1),
        targets["normals_mask"],
        targets["query_mask"],
    )


def displacement_loss(predictions, targets):
    displacement = targets["displacement"].float()
    norm = displacement.norm(dim=-1, keepdim=True)
    transformed = displacement * (torch.log1p(norm / 1e-4) / norm.clamp_min(1e-12))
    return masked_mean(
        (predictions.displacement.float() - transformed).abs().sum(-1),
        targets["displacement_mask"],
        targets["query_mask"],
    )


LOSSES = {
    "points": points_loss,
    "point_confidence": point_confidence_loss,
    "uv": uv_loss,
    "visibility": visibility_loss,
    "normals": normals_loss,
    "displacement": displacement_loss,
}


def compute_losses(predictions, targets, weights):
    terms = {name: LOSSES[name](predictions, targets) for name in weights}
    # Keep every head connected with a zero gradient so DDP observes all parameters.
    loss = predictions.points.new_zeros((), dtype=torch.float32)
    for f in fields(predictions):
        loss = loss + getattr(predictions, f.name).float().sum() * 0
    for name, value in terms.items():
        loss = loss + weights[name] * value
    return loss.mean(), {name: value.detach().mean() for name, value in terms.items()}
