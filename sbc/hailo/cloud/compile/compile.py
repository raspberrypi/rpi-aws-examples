"""The compile job: turn the trained model into a HEF for the Hailo-10H, check it, and package it for the Pi.

SageMaker runs this image as a processing job, after training (the state machine rpi-ex-hailo-train):

    /opt/ml/processing/input/model.tar.gz   in: from the training job (model.onnx, labels.json, manifest.json, calib/)
    /opt/ml/processing/output/              out, to s3://<bucket>/runs/<run>/output/:
        model.zip      model.hef, labels.json, manifest.json: the artefact of the rpi-ex.HailoModel component
        metrics.json   the training job's scores on the validation images
        compile.log    everything the compiler printed

The compile is Hailo's Model Zoo command, given the network, the end nodes and the class count on its command
line; nothing of the Model Zoo or the compiler is in this repository. Three checks fail the job:

1. the compiler's exit code, and a HEF written;
2. the end nodes: the compiler's last "End nodes mapped" line must name exactly the six head convolutions below.
   Left to itself, the parser can stop elsewhere in a fine-tuned export, and NMS then fails or is wrong;
3. the output: one calibration image through the compiler's emulator (quantised) must give Hailo's NMS output by
   class, with one row per label. This is as far as a HEF can be checked without a Hailo device.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tarfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

IN = Path("/opt/ml/processing/input")
OUT = Path("/opt/ml/processing/output")
WORK = Path("/tmp/compile")
CHIP = "hailo10h"
SCORE_THRESHOLD = 0.35
# YOLOv8's detection head, as Ultralytics 8.4.175 exports it: per stride, the box then the class convolution.
END_NODES = [
    "/model.22/cv2.0/cv2.0.2/Conv", "/model.22/cv3.0/cv3.0.2/Conv",
    "/model.22/cv2.1/cv2.1.2/Conv", "/model.22/cv3.1/cv3.1.2/Conv",
    "/model.22/cv2.2/cv2.2.2/Conv", "/model.22/cv3.2/cv3.2.2/Conv",
]
MAPPED = re.compile(r"End nodes mapped from original model: (.*)")
NMS_INPUT = re.compile(r"output_from_\w+_to_yolov8_nms_postprocess: Pass")


def fail(message: str, log: str = "") -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    if log:
        (OUT / "compile.log").write_text(log)
    # SageMaker reports this file's text as the processing job's ExitMessage.
    Path("/opt/ml/output").mkdir(parents=True, exist_ok=True)
    Path("/opt/ml/output/message").write_text(message[:1000])
    print(message, file=sys.stderr)
    sys.exit(1)


def unpack() -> Path:
    archives = sorted(IN.rglob("model.tar.gz"))
    if len(archives) != 1:
        fail(f"expected one model.tar.gz from the training job, found {len(archives)}")
    model = WORK / "model"
    model.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archives[0]) as tar:
        tar.extractall(model, filter="data")
    return model


def end_nodes_problem(log: str) -> str | None:
    found = MAPPED.findall(log)
    if not found:
        return "the compiler's log does not say which end nodes it used"
    names = re.findall(r"'([^']*)'", found[-1])
    if names != END_NODES:
        return f"the compiler stopped at {names}, not at YOLOv8's head convolutions {END_NODES}"
    if len(NMS_INPUT.findall(log)) != len(END_NODES):
        return "the compiler did not connect all six head convolutions to its YOLOv8 NMS"
    return None


def emulator_classes(har: Path, image: Path, size: int) -> int:
    """Run one image through the quantised emulator; return the class count of its NMS-by-class output."""
    import numpy as np
    from hailo_sdk_client import ClientRunner, InferenceContext
    from PIL import Image

    with Image.open(image) as im:
        frame = np.asarray(im.convert("RGB").resize((size, size)), dtype=np.float32)
    runner = ClientRunner(har=str(har))
    with runner.infer_context(InferenceContext.SDK_QUANTIZED) as ctx:
        out = np.asarray(runner.infer(ctx, frame[np.newaxis]))
    if out.ndim != 4 or out.shape[2] != 5:  # (batch, classes, 5, boxes)
        fail(f"the emulator's output has shape {out.shape}, not Hailo's NMS by class")
    return int(out.shape[1])


def main() -> None:
    model = unpack()
    manifest = json.loads((model / "manifest.json").read_text())
    labels = json.loads((model / "labels.json").read_text())
    network = manifest["network"]
    size = manifest["input"]["width"]
    calib = model / "calib"
    build = WORK / "build"
    build.mkdir(parents=True, exist_ok=True)
    cmd = ["hailomz", "compile", network, "--ckpt", str(model / "model.onnx"), "--hw-arch", CHIP,
           "--calib-path", str(calib), "--classes", str(len(labels)),
           "--start-node-names", "images", "--end-node-names", *END_NODES]
    print(" ".join(cmd), flush=True)
    lines = []
    with subprocess.Popen(cmd, cwd=build, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as p:
        for line in p.stdout:
            print(line, end="")
            lines.append(line)
    log = "".join(lines)
    hef, har = build / f"{network}.hef", build / f"{network}.har"
    if p.returncode != 0 or not hef.is_file():
        fail(f"the compiler failed (exit {p.returncode}); see compile.log and the job's log", log)
    problem = end_nodes_problem(log)
    if problem:
        fail(problem, log)
    classes = emulator_classes(har, min(calib.iterdir()), size)
    if classes != len(labels):
        fail(f"the HEF's NMS has {classes} classes; the labels name {len(labels)}", log)
    print(f"checks passed: end nodes, NMS by class with {classes} classes")

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "compile.log").write_text(log)
    (OUT / "metrics.json").write_text(json.dumps(manifest.get("metrics", {}), indent=1))
    manifest.update({"chip": CHIP, "scoreThreshold": SCORE_THRESHOLD,
                     "dataflowCompiler": Path("/opt/dfc-version").read_text().strip(),
                     "compiled": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
    with zipfile.ZipFile(OUT / "model.zip", "w", zipfile.ZIP_DEFLATED) as z:
        z.write(hef, "model.hef")
        z.writestr("labels.json", json.dumps(labels))
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
    print(f"model.zip: {hef.stat().st_size} bytes of HEF, {len(labels)} labels")


if __name__ == "__main__":
    main()
