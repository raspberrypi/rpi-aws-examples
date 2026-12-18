"""Check a YOLO-format dataset, and lay it out for Ultralytics. Standard library only, so that it runs on your
computer as well as in the training job:

    python3 dataset.py check DIR        tools/hailo-upload runs this before it uploads
    python3 dataset.py pack DIR ZIP     … and this, to zip only the dataset's own files
    python3 dataset.py prepare DIR OUT  train.py runs this in the training job

What it accepts (sbc/hailo/README.md, "The dataset"):

    DIR/data.yaml                 names: a list, or a map from 0, 1, … (Ultralytics' format); or DIR/classes.txt,
                                  one name per line (Label Studio's and CVAT's YOLO exports)
    DIR/images/[train|val/]…      .jpg, .jpeg or .png, in any folders below images/
    DIR/labels/[train|val/]…      for each image, a .txt at the same path below labels/: one line per object,
                                  "class cx cy w h", normalised to 0–1. No file, or an empty one: no objects

A zip with one top-level folder holding all this is fine too. With no val/ split, prepare holds back 10% of the
images, chosen by a fixed seed.
"""

from __future__ import annotations

import json
import random
import re
import shutil
import sys
import zipfile
from pathlib import Path

IMAGE_TYPES = {".jpg", ".jpeg", ".png"}
NAME = re.compile(r"^[A-Za-z0-9 _-]{1,64}$")
SPLITS = {"train": "train", "val": "val", "valid": "val", "validation": "val", "test": "val"}
VAL_FRACTION = 0.1
SEED = 0
MAX_LISTED = 30  # problems listed before "and N more"


def find_root(path: Path) -> Path:
    """The folder holding images/: the one given, or its only subfolder (a zip of a folder)."""
    if (path / "images").is_dir():
        return path
    subs = [p for p in path.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))]
    if len(subs) == 1 and (subs[0] / "images").is_dir():
        return subs[0]
    return path


def _yaml_names(text: str) -> list[str] | None:
    """names from a data.yaml: PyYAML when it is there (the training image), else the forms Ultralytics writes."""
    try:
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        names = (yaml.safe_load(text) or {}).get("names")
    else:
        names = None
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^names:\s*(.*)$", line)
            if not m:
                continue
            rest = m.group(1).strip()
            if rest.startswith("["):
                names = [n.strip().strip("'\"") for n in rest.strip("[]").split(",") if n.strip()]
            else:
                names = {}
                for item in lines[i + 1:]:
                    if item and not item[0].isspace():
                        break
                    k = re.match(r"^\s+(\d+)\s*:\s*(.+?)\s*$", item)
                    d = re.match(r"^\s+-\s*(.+?)\s*$", item)
                    if k:
                        names[int(k.group(1))] = k.group(2).strip("'\"")
                    elif d:
                        names[len(names)] = d.group(1).strip("'\"")
            break
    if isinstance(names, dict):
        keys = sorted(int(k) for k in names)
        if keys != list(range(len(keys))):
            return None
        return [str(names[k] if k in names else names[str(k)]) for k in keys]
    if isinstance(names, list):
        return [str(n) for n in names]
    return None


def read_names(root: Path) -> tuple[list[str], list[str]]:
    problems = []
    if (root / "data.yaml").is_file():
        names = _yaml_names((root / "data.yaml").read_text())
        if names is None:
            problems.append("data.yaml: no 'names' list, or its numbers do not run 0, 1, 2, …")
            names = []
    elif (root / "classes.txt").is_file():
        names = [n.strip() for n in (root / "classes.txt").read_text().splitlines() if n.strip()]
    else:
        return [], ["no data.yaml or classes.txt: nothing names the classes"]
    if not names:
        problems.append("no class names")
    for n in names:
        if not NAME.match(n):
            problems.append(f"class name {n!r}: use letters, digits, space, '_' or '-', at most 64 characters")
    if len(set(names)) != len(names):
        problems.append("class names repeat")
    return names, problems


def find_items(root: Path) -> list[tuple[str | None, Path, Path]]:
    """(split or None, image, label path) for every image below images/."""
    items = []
    images = root / "images"
    for image in sorted(images.rglob("*")):
        if not image.is_file() or image.suffix.lower() not in IMAGE_TYPES:
            continue
        rel = image.relative_to(images)
        split = SPLITS.get(rel.parts[0].lower()) if len(rel.parts) > 1 else None
        items.append((split, image, (root / "labels" / rel).with_suffix(".txt")))
    return items


def check_label(path: Path, classes: int) -> tuple[list[int], list[str]]:
    """The class of each box in one label file, and what is wrong with it."""
    found, problems = [], []
    if not path.is_file():
        return found, problems
    for n, line in enumerate(path.read_text().splitlines(), 1):
        fields = line.split()
        if not fields:
            continue
        where = f"{path.name} line {n}"
        if len(fields) != 5:
            problems.append(f"{where}: {len(fields)} values, not 5 (class cx cy w h)")
            continue
        try:
            cls = int(fields[0])
            cx, cy, w, h = (float(v) for v in fields[1:])
        except ValueError:
            problems.append(f"{where}: not numbers")
            continue
        if not 0 <= cls < classes:
            problems.append(f"{where}: class {cls}, but there are {classes} classes (0 to {classes - 1})")
        elif not (0 <= cx <= 1 and 0 <= cy <= 1 and 0 < w <= 1 and 0 < h <= 1):
            problems.append(f"{where}: values must be normalised to 0–1, with width and height above 0")
        else:
            found.append(cls)
    return found, problems


def check(path: Path) -> dict:
    root = find_root(path)
    names, problems = read_names(root)
    warnings = []
    if not (root / "images").is_dir():
        problems.append(f"no images/ folder in {path}")
        return {"root": root, "names": names, "items": [], "problems": problems, "warnings": warnings}
    items = find_items(root)
    if not items:
        problems.append("no .jpg, .jpeg or .png images below images/")
    boxes = [0] * len(names)
    unlabelled = 0
    for _, _, label in items:
        found, label_problems = check_label(label, len(names))
        problems += label_problems
        for c in found:
            boxes[c] += 1
        unlabelled += not found
    if items and not any(boxes):
        problems.append("no boxes in any label file")
    if "person" in [n.lower() for n in names]:
        warnings.append("a class is called 'person': the general model already finds people; name the people instead")
    if 0 < len(items) < 100:
        warnings.append(f"{plural(len(items), 'image')}: at least 100 is better")
    for n, count in zip(names, boxes, strict=False):
        if count < 50:
            warnings.append(f"class {n!r}: {plural(count, 'box')}; at least 50 is better")
    return {"root": root, "names": names, "items": items, "boxes": dict(zip(names, boxes, strict=False)),
            "unlabelled": unlabelled, "problems": problems, "warnings": warnings}


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}{'es' if word.endswith(('s', 'x')) else 's'}"


def report(result: dict) -> str:
    lines = [f"{plural(len(result['items']), 'image')}, {plural(len(result['names']), 'class')}"]
    for n, count in result.get("boxes", {}).items():
        lines.append(f"  {n}: {plural(count, 'box')}")
    if result.get("unlabelled"):
        lines.append(f"  {plural(result['unlabelled'], 'image')} with no boxes (background)")
    for w in result["warnings"]:
        lines.append(f"warning: {w}")
    problems = result["problems"]
    for p in problems[:MAX_LISTED]:
        lines.append(f"problem: {p}")
    if len(problems) > MAX_LISTED:
        lines.append(f"problem: … and {len(problems) - MAX_LISTED} more")
    return "\n".join(lines)


def prepare(path: Path, out: Path) -> dict:
    """Ultralytics' layout in OUT, with flat file names (Ultralytics finds a label by replacing the last /images/
    in an image's path with /labels/), and data.yaml with an absolute path. Returns check()'s result plus counts."""
    result = check(path)
    if result["problems"]:
        return result
    items = result["items"]
    if not any(split == "val" for split, _, _ in items):
        order = list(range(len(items)))
        random.Random(SEED).shuffle(order)
        held = set(order[:max(1, round(len(items) * VAL_FRACTION))])
        items = [("val" if i in held else "train", image, label) for i, (_, image, label) in enumerate(items)]
    images_root = result["root"] / "images"
    counts = {"train": 0, "val": 0}
    for split, image, label in items:
        split = split or "train"
        flat = "__".join(image.relative_to(images_root).parts)
        (out / "images" / split).mkdir(parents=True, exist_ok=True)
        (out / "labels" / split).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image, out / "images" / split / flat)
        if label.is_file():
            shutil.copyfile(label, (out / "labels" / split / flat).with_suffix(".txt"))
        counts[split] += 1
    # JSON is YAML too.
    data = {"path": str(out.resolve()), "train": "images/train", "val": "images/val",
            "names": dict(enumerate(result["names"]))}
    (out / "data.yaml").write_text(json.dumps(data, indent=1))
    result["counts"] = counts
    return result


def pack(path: Path, out: Path) -> dict:
    """Zip the class names, the images and their label files, and nothing else."""
    result = check(path)
    if result["problems"]:
        return result
    root = result["root"]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:  # images are compressed already
        for name in ("data.yaml", "classes.txt"):
            if (root / name).is_file():
                z.write(root / name, name)
        for _, image, label in result["items"]:
            z.write(image, image.relative_to(root).as_posix())
            if label.is_file():
                z.write(label, label.relative_to(root).as_posix())
    return result


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "check":
        result = check(Path(argv[1]))
    elif len(argv) == 3 and argv[0] == "pack":
        result = pack(Path(argv[1]), Path(argv[2]))
    elif len(argv) == 3 and argv[0] == "prepare":
        result = prepare(Path(argv[1]), Path(argv[2]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    print(report(result))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
