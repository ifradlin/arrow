"""Prepare raw PointOdyssey train and val recordings for ARROW."""

import argparse
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from PIL import Image
from scipy import ndimage

from arrow.data.io import write_depth


def camera_poses(extrinsics):
    poses = np.tile(np.eye(4, dtype=np.float32), (len(extrinsics), 1, 1))
    rotations = poses[:, :3, :3]
    rotations[:] = extrinsics[:, :3, :3].transpose(0, 2, 1)
    poses[:, :3, 3] = -(rotations @ extrinsics[:, :3, 3:4])[..., 0]
    for rotation in rotations:
        if np.linalg.norm(rotation.T @ rotation - np.eye(3)) > 1e-6:
            u, _, vh = np.linalg.svd(rotation.astype(np.float64))
            rotation[:] = u @ vh
        if np.linalg.det(rotation) < 0:
            rotation[:, 0] *= -1
    return poses


def motion_mask(instance, depth, labels):
    """Map reviewed instances and depth-supported unlabelled regions to motion labels."""
    unlabelled = instance == -1
    regions = np.empty(instance.shape, dtype=np.int32)
    ndimage.label(unlabelled & np.isfinite(depth), np.ones((3, 3)), output=regions)
    sizes = np.bincount(regions.ravel())
    solid = (regions != 0) & (sizes[regions] >= 64)
    mask = np.full(instance.shape, -1, dtype=np.int16)
    mask[np.isin(instance, labels["dynamic"])] = 0
    mask[np.isin(instance, labels["broken"])] = -2
    mask[solid] = {"static": -1, "dynamic": 0, "ignore": -2}[labels["unlabelled"]]

    dropout = unlabelled & ~solid
    if dropout.any() and not dropout.all():
        distance = np.empty(instance.shape, dtype=np.float64)
        nearest = np.empty((2, *instance.shape), dtype=np.int32)
        ndimage.distance_transform_edt(dropout, return_indices=True, distances=distance, indices=nearest)
        mask[dropout] = mask[tuple(nearest[:, dropout])]
        # Keep large missing regions and their 15-pixel margin as background.
        far = distance > 15
        if far.any():
            ndimage.distance_transform_edt(~far, distances=distance)
            mask[distance <= 15] = -1
    return mask


def prepare_scene(raw, output, labels):
    for folder in ("color", "depth", "normal", "dynamic_instance"):
        (output / folder).mkdir(parents=True)
    fields = {
        "image": {"format": "image"},
        "depth": {"format": "depth_moge"},
        "normal": {"format": "normal_moge"},
        "dynamic_instance": {"format": "segmentation_moge"},
        "pose": {"format": "npy", "path": "pose.npy"},
    }
    with np.load(raw / "anno.npz") as anno:
        intrinsics = anno["intrinsics"]
        poses = camera_poses(anno["extrinsics"])
        np.save(output / "pose.npy", poses)
        tracks = {
            "point_tracks_3d": "trajs_3d",
            "point_tracks_2d": "trajs_2d",
            "valid_points_mask": "valids",
            "visible_points_mask": "visibs",
        }
        for field, key in tracks.items():
            np.save(output / f"{field}.npy", anno[key])
            fields[field] = {"format": "npy", "path": f"{field}.npy"}

    color_ids = {0: -1}
    events = []
    for i, (K, pose) in enumerate(zip(intrinsics, poses, strict=True)):
        frame = f"{i:05d}"
        camera: dict = {field: {"slice": {"0": i}} for field in ("pose", *tracks)}
        camera["image"] = f"color/{frame}.jpg"
        copyfile(raw / "rgbs" / f"rgb_{frame}.jpg", output / camera["image"])

        with Image.open(raw / "depths" / f"depth_{frame}.png") as image:
            depth = np.asarray(image, dtype=np.float32) / 65535 * 1000
        depth[depth == 0] = np.nan
        camera["depth"] = f"depth/{frame}.png"
        write_depth(output / camera["depth"], depth)
        h, w = depth.shape
        camera["params"] = {"fx": float(K[0, 0] / w), "fy": float(K[1, 1] / h),
                            "cx": float((K[0, 2] + 0.5) / w), "cy": float((K[1, 2] + 0.5) / h)}

        normal_path = raw / "normals" / f"normal_{frame}.jpg"
        if normal_path.is_file() and normal_path.stat().st_size:
            with Image.open(normal_path) as image:
                normal = np.asarray(image.convert("RGB"), dtype=np.float32) / 255 * 2 - 1
            normal /= np.linalg.norm(normal, axis=-1, keepdims=True) + 1e-8
            # Blender Z-up to the pose's Y-up world, then world to camera.
            normal = (normal[..., [0, 2, 1]] * np.array([1, 1, -1], np.float32)) @ pose[:3, :3]
            encoded = (normal.clip(-1, 1) * [0.5, -0.5, -0.5] + 0.5) * 65535
            encoded[~np.isfinite(depth)] = 0
            camera["normal"] = f"normal/{frame}.png"
            _, png = cv2.imencode(".png", encoded.round().astype(np.uint16)[..., ::-1])
            png.tofile(output / camera["normal"])

        with Image.open(raw / "masks" / f"mask_{frame}.png") as image:
            rgb = np.asarray(image.convert("RGB"), dtype=np.uint32)
        # IDs follow first appearance, in RGB order within each frame.
        colors, indices = np.unique((rgb[..., 0] << 16) | (rgb[..., 1] << 8) | rgb[..., 2],
                                    return_inverse=True)
        ids = np.array([color_ids.setdefault(color, len(color_ids) - 1) for color in colors])
        mask = motion_mask(ids[indices], depth, labels)
        camera["dynamic_instance"] = f"dynamic_instance/{frame}.png"
        Image.fromarray(mask.astype(np.uint16)).save(output / camera["dynamic_instance"])
        events.append({"id": i, "index": {"seq_camera": i}, "entities": {"camera": camera}})

    moving = labels["profile"] == "moving_background"
    attrs = {
        "background": "flat" if moving else labels["profile"],
        "outstanding": ["moving_background_objects"] if moving else [],
    }
    metadata = {
        "camera_convention": {"coordinates": "RDF", "space": "cam2world"},
        "metadata": {"scene_attributes": attrs},
        "entities": {"camera": {"type": "camera"}},
        "data_specs": {"entities": {"camera": fields}},
        "events": events,
    }
    (output / "scene_meta.json").write_text(json.dumps(metadata) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Extracted PointOdyssey root")
    parser.add_argument("--output", type=Path, required=True, help="Prepared pointodyssey directory")
    parser.add_argument("--scene", help="Prepare one scene, e.g. train/r0_new")
    args = parser.parse_args()
    scenes = json.loads(Path(__file__).with_suffix(".json").read_text())
    if args.scene and args.scene not in scenes:
        parser.error(f"{args.scene} is outside the selected train/val scenes")
    selected = [args.scene] if args.scene else scenes
    for name in selected:
        target = args.output / name
        if (target / "scene_meta.json").is_file():
            continue
        print(f"Preparing {name}", flush=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as tmp:
            scene = Path(tmp) / target.name
            prepare_scene(args.root / name, scene, scenes[name])
            scene.rename(target)
    complete = [name for name in scenes if (args.output / name / "scene_meta.json").is_file()]
    index = args.output / ".train_val_track3d.txt"
    with TemporaryDirectory(dir=args.output) as tmp:
        staged = Path(tmp) / index.name
        staged.write_text("".join(f"{name}\n" for name in complete))
        staged.replace(index)


if __name__ == "__main__":
    main()
