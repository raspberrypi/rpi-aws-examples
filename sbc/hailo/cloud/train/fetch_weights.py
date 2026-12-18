"""Download the YOLOv8 COCO weights that training starts from, and check each against its pinned SHA-256."""

import hashlib
import sys
import urllib.request
from pathlib import Path

BASE = "https://github.com/ultralytics/assets/releases/download/v8.4.0/"
WEIGHTS = {
    "yolov8n.pt": "f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36",
    "yolov8s.pt": "1f47a78bf100391c2a140b7ac73a1caae18c32779be7d310658112f7ac9aa78a",
}

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
for name, sha256 in WEIGHTS.items():
    with urllib.request.urlopen(BASE + name, timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != sha256:
        sys.exit(f"{name}: SHA-256 does not match the pinned value")
    (out / name).write_bytes(data)
    print(f"{name}: {len(data)} bytes, hash checked")
