"""The training job: fine-tune YOLOv8 on the uploaded dataset and export it to ONNX for the compiler.

SageMaker runs this image as a training job (the state machine rpi-ex-hailo-train starts it):

    /opt/ml/input/config/hyperparameters.json   {"size": "n" or "s", "epochs": "50"}
    /opt/ml/input/data/dataset/dataset.zip      the dataset, as tools/hailo-upload put it
    /opt/ml/model/                              out; SageMaker uploads it as model.tar.gz, which the compile step reads:
        model.onnx, labels.json, manifest.json, metrics.json, calib/ (images to calibrate the compiler with)

A dataset that breaks the rules fails the job with the reasons, which the state machine and hailo-train show.
"""

from __future__ import annotations

import json
import random
import shutil
import sys
import zipfile
from pathlib import Path

import dataset

ML = Path("/opt/ml")
WORK = Path("/tmp/work")
INPUT_SIZE = 640
CALIBRATION_MAX = 1024  # below this, the compiler optimises less (its level 0); the README says so
SIZES = ("n", "s")


def fail(message: str) -> None:
    """End the job, with the reason where SageMaker reports it (the job's FailureReason)."""
    (ML / "output").mkdir(parents=True, exist_ok=True)
    (ML / "output" / "failure").write_text(message[:1000])
    print(message, file=sys.stderr)
    sys.exit(1)


def settings() -> tuple[str, int]:
    path = ML / "input" / "config" / "hyperparameters.json"
    hp = json.loads(path.read_text()) if path.exists() else {}
    size = str(hp.get("size", "n"))
    if size not in SIZES:
        fail(f"size {size!r}: use one of {', '.join(SIZES)}")
    try:
        epochs = int(hp.get("epochs", 50))
    except ValueError:
        fail(f"epochs {hp.get('epochs')!r} is not a whole number")
    if not 1 <= epochs <= 1000:
        fail("epochs must be from 1 to 1000")
    return size, epochs


def unpack() -> Path:
    zips = sorted((ML / "input" / "data" / "dataset").glob("*.zip"))
    if len(zips) != 1:
        fail(f"expected one dataset zip, found {len(zips)}: upload it with tools/hailo-upload")
    raw = WORK / "raw"
    with zipfile.ZipFile(zips[0]) as z:
        z.extractall(raw)  # zipfile drops absolute paths and '..' from member names
    return raw


def main() -> None:
    size, epochs = settings()
    raw = unpack()
    data = WORK / "data"
    result = dataset.prepare(raw, data)
    print(dataset.report(result))
    if result["problems"]:
        fail("the dataset breaks the rules:\n" + "\n".join(result["problems"][:20]))
    names = result["names"]
    print(f"training yolov8{size} for {epochs} epochs: {result['counts']['train']} images, "
          f"{result['counts']['val']} held back to validate")

    import torch  # after the dataset checks, which need neither
    import ultralytics
    from ultralytics import YOLO

    device = 0 if torch.cuda.is_available() else "cpu"
    print(f"device: {torch.cuda.get_device_name(0) if device == 0 else 'CPU'}")
    YOLO(f"/opt/weights/yolov8{size}.pt").train(
        data=str(data / "data.yaml"), epochs=epochs, imgsz=INPUT_SIZE, batch=16, device=device, workers=2,
        project=str(WORK / "runs"), name="train", exist_ok=True, plots=False)
    best = WORK / "runs" / "train" / "weights" / "best.pt"
    v = YOLO(str(best)).val(data=str(data / "data.yaml"), split="val", device=device, plots=False)
    onnx = YOLO(str(best)).export(format="onnx", imgsz=INPUT_SIZE, opset=11, dynamic=False, simplify=True)

    out = ML / "model"
    out.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(onnx, out / "model.onnx")
    metrics = {"mAP50": round(float(v.box.map50), 4), "mAP50_95": round(float(v.box.map), 4),
               "images": result["counts"], "boxes": result["boxes"], "size": size, "epochs": epochs}
    (out / "metrics.json").write_text(json.dumps(metrics, indent=1))
    (out / "labels.json").write_text(json.dumps(names))
    (out / "manifest.json").write_text(json.dumps({
        "network": f"yolov8{size}", "input": {"width": INPUT_SIZE, "height": INPUT_SIZE, "colourOrder": "RGB"},
        "labels": names, "ultralytics": ultralytics.__version__, "metrics": metrics}, indent=1))
    # Calibration images for the compiler: a seeded sample of the training images.
    train_images = sorted((data / "images" / "train").iterdir())
    random.Random(0).shuffle(train_images)
    (out / "calib").mkdir(exist_ok=True)
    for image in train_images[:CALIBRATION_MAX]:
        shutil.copyfile(image, out / "calib" / image.name)
    print(f"done: mAP50 {metrics['mAP50']}, mAP50-95 {metrics['mAP50_95']} on the validation images; "
          f"{min(len(train_images), CALIBRATION_MAX)} calibration images")


if __name__ == "__main__":
    main()
