"""Greengrass component rpi-ex.HailoDetect: the camera through two YOLOv8 models on the Hailo-10H, shown on a local
web page, with counts sent to AWS IoT.

    detect.py [--model DIR] [--general HEF] [--port 8080] [--bind 0.0.0.0] [--score-threshold 0.35]
              [--tuned-score-threshold 0.25] [--match-iou 0.5] [--publish-interval 10]

- The **general** model is Raspberry Pi OS's yolov8m_h10.hef (hailo-models): COCO's 80 classes.
- The **fine-tuned** model is rpi-ex.HailoModel's model.zip, unpacked in --model: model.hef and labels.json, the
  classes it was trained on.
- Where a fine-tuned box overlaps a general one (IoU at least --match-iou), whatever its class, the fine-tuned one
  takes its place: one label for each object, the more specific one. A teddy bear becomes the toy it is; a person
  becomes the person they are, and a person left as "person" is someone the fine-tuned model does not know.
  Without --model, only the general model runs; with --general '', only the fine-tuned one.

The page, on --port: / (the view), /stream.mjpg (the frames with boxes drawn), /detections.json (the latest
results). It has no password: keep it on a network you trust, or use --bind 127.0.0.1 and an SSH tunnel.
Under Greengrass, it publishes the count of each label to rpi/<thing>/detections every --publish-interval seconds
(0: never). No image leaves the Pi.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

GENERAL_HEF = "/usr/share/hailo-models/yolov8m_h10.hef"
FRAME_SIZE = (1280, 720)
PAD = 114  # the grey of YOLOv8's own letterbox
INFER_TIMEOUT_MS = 10000
COCO = [  # COCO's 80 classes, in the order YOLOv8 numbers them
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis",
    "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich",
    "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch", "potted plant", "bed",
    "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone", "microwave", "oven",
    "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier",
    "toothbrush",
]
# Colours, BGR as OpenCV draws them: the fine-tuned model's detections stand out, the general model's are grey.
COLOURS = {"tuned": (230, 160, 40), "general": (170, 170, 170)}


# --- the pure parts: tested without a camera or a Hailo device ---------------------------------------------------

def letterbox(rgb: np.ndarray, size: int) -> tuple[np.ndarray, float, int, int]:
    """Scale to fit size x size keeping the aspect ratio, centred on grey. Returns the image, scale and padding."""
    import cv2

    h, w = rgb.shape[:2]
    scale = min(size / w, size / h)
    nw, nh = round(w * scale), round(h * scale)
    out = np.full((size, size, 3), PAD, dtype=np.uint8)
    px, py = (size - nw) // 2, (size - nh) // 2
    out[py:py + nh, px:px + nw] = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return out, scale, px, py


def decode(per_class: list, labels: list[str], size: int, scale: float, px: int, py: int, frame_w: int,
           frame_h: int, threshold: float) -> list[dict]:
    """Hailo's NMS output by class (per class, rows of y_min, x_min, y_max, x_max, score, normalised to the model's
    input) to detections: label, score, and box [x, y, w, h] normalised to the frame."""
    found = []
    for cls, rows in enumerate(per_class):
        for y0, x0, y1, x1, score in np.asarray(rows, dtype=np.float32).reshape(-1, 5):
            if score < threshold or cls >= len(labels):
                continue
            # Input coordinates -> frame pixels, undoing the letterbox; then normalised and clipped.
            fx0, fx1 = ((np.array([x0, x1]) * size - px) / scale).clip(0, frame_w)
            fy0, fy1 = ((np.array([y0, y1]) * size - py) / scale).clip(0, frame_h)
            if fx1 <= fx0 or fy1 <= fy0:
                continue
            found.append({"label": labels[cls], "score": round(float(score), 3),
                          "box": [round(float(v), 4) for v in (fx0 / frame_w, fy0 / frame_h,
                                                                (fx1 - fx0) / frame_w, (fy1 - fy0) / frame_h)]})
    return sorted(found, key=lambda d: -d["score"])


def iou(a: list[float], b: list[float]) -> float:
    ax1, ay1, bx1, by1 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax1, bx1) - max(a[0], b[0]))
    ih = max(0.0, min(ay1, by1) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def merge(general: list[dict], tuned: list[dict], min_iou: float) -> list[dict]:
    """One list, each detection marked with its model. A general detection that a fine-tuned one overlaps (IoU at
    least min_iou), whatever its class, is dropped: the fine-tuned one takes its place, and records its label."""
    kept = [dict(d, model="general") for d in general]
    out = []
    for t in sorted(tuned, key=lambda d: -d["score"]):
        t = dict(t, model="tuned")
        under = [g for g in kept if iou(g["box"], t["box"]) >= min_iou]
        if under:
            t["replaces"] = max(under, key=lambda g: iou(g["box"], t["box"]))["label"]
            kept = [g for g in kept if g not in under]
        out.append(t)
    return sorted(out + kept, key=lambda d: (d["model"] != "tuned", -d["score"]))


def counts(detections: list[dict]) -> dict[str, int]:
    found: dict[str, int] = {}
    for d in detections:
        found[d["label"]] = found.get(d["label"], 0) + 1
    return dict(sorted(found.items()))


def draw(bgr: np.ndarray, detections: list[dict]) -> None:
    import cv2

    h, w = bgr.shape[:2]
    for d in reversed(detections):  # the fine-tuned model's last, on top
        x, y, bw, bh = d["box"]
        p0, p1 = (int(x * w), int(y * h)), (int((x + bw) * w), int((y + bh) * h))
        colour, text = COLOURS[d["model"]], f"{d['label']} {d['score']:.2f}"
        cv2.rectangle(bgr, p0, p1, colour, 3 if d["model"] == "tuned" else 2)
        (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 1)
        top = max(p0[1], th + 6)
        cv2.rectangle(bgr, (p0[0], top - th - 6), (p0[0] + tw + 6, top), colour, -1)
        cv2.putText(bgr, text, (p0[0] + 3, top - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)


# --- the Hailo-10H ----------------------------------------------------------------------------------------------

class Model:
    """One HEF on the shared device, through HailoRT's InferModel API, one frame at a time."""

    def __init__(self, vdevice, hp, hef: str, labels: list[str]):
        self.labels = labels
        classes = hp.HEF(hef).get_output_vstream_infos()[0].nms_shape.number_of_classes
        if classes != len(labels):
            raise SystemExit(f"{hef}: its NMS has {classes} classes, but there are {len(labels)} labels")
        self.infer_model = vdevice.create_infer_model(hef)
        self.infer_model.set_batch_size(1)
        self.infer_model.input().set_format_type(hp.FormatType.UINT8)
        out = self.infer_model.output()
        if not out.is_nms:
            raise SystemExit(f"{hef}: its output is not Hailo's NMS; compile it with NMS post-processing")
        out.set_format_type(hp.FormatType.FLOAT32)
        out.set_format_order(hp.FormatOrder.HAILO_NMS_BY_CLASS)
        self.size = self.infer_model.input().shape[0]
        self.output_name = self.infer_model.output_names[0]
        self.buffer = np.empty(out.shape, dtype=np.float32)
        self._context = self.infer_model.configure()
        self.configured = self._context.__enter__()

    def infer(self, rgb_square: np.ndarray) -> list:
        bindings = self.configured.create_bindings(output_buffers={self.output_name: self.buffer})
        bindings.input().set_buffer(np.ascontiguousarray(rgb_square))
        self.configured.run([bindings], INFER_TIMEOUT_MS)
        return bindings.output().get_buffer()  # per class, rows of y_min, x_min, y_max, x_max, score

    def close(self) -> None:
        self._context.__exit__(None, None, None)


# --- the web page -----------------------------------------------------------------------------------------------

class Latest:
    """The newest frame (JPEG) and results, for every viewer."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpeg = b""
        self.json = b"{}"
        self.seq = 0

    def put(self, jpeg: bytes, results: dict) -> None:
        with self.cond:
            self.jpeg, self.json, self.seq = jpeg, json.dumps(results).encode(), self.seq + 1
            self.cond.notify_all()


def serve(latest: Latest, bind: str, port: int, page: bytes) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet: one line per frame otherwise
            pass

        def send(self, body: bytes, kind: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.send(page, "text/html; charset=utf-8")
            elif self.path == "/detections.json":
                with latest.cond:
                    body = latest.json
                self.send(body, "application/json")
            elif self.path == "/stream.mjpg":
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seen = -1
                try:
                    while True:
                        with latest.cond:
                            latest.cond.wait_for(lambda seen=seen: latest.seq != seen, timeout=5)
                            seen, jpeg = latest.seq, latest.jpeg
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.send_error(404)

    server = ThreadingHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- AWS IoT, through the nucleus -------------------------------------------------------------------------------

class Publisher:
    """Publishes over Greengrass IPC when running as a component; otherwise only logs."""

    def __init__(self):
        self.thing = os.environ.get("AWS_IOT_THING_NAME")
        self.ipc = None
        if self.thing:
            from awsiot.greengrasscoreipc.clientv2 import GreengrassCoreIPCClientV2

            self.ipc = GreengrassCoreIPCClientV2()

    def publish(self, leaf: str, message: dict) -> None:
        if self.ipc is None:
            return
        from awsiot.greengrasscoreipc.model import QOS

        topic = f"rpi/{self.thing}/{leaf}"
        try:
            self.ipc.publish_to_iot_core(topic_name=topic, qos=QOS.AT_MOST_ONCE, payload=json.dumps(message))
        except Exception as exc:  # noqa: BLE001 - the nucleus reconnects; keep detecting
            print(f"publish to {topic} failed: {exc!r}", flush=True)


# --- the loop ---------------------------------------------------------------------------------------------------

def options(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--model", default="", help="the fine-tuned model's folder (model.hef, labels.json)")
    p.add_argument("--general", default=GENERAL_HEF, help="the general model's HEF; '' for none")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--bind", default="0.0.0.0")  # every interface: a page for the local network
    p.add_argument("--score-threshold", type=float, default=0.35, help="the general model's")
    # Lower: a model fine-tuned on a few hundred photos is less sure of itself than one trained on COCO.
    p.add_argument("--tuned-score-threshold", type=float, default=0.25, help="the fine-tuned model's")
    p.add_argument("--match-iou", type=float, default=0.5, help="overlap at which a fine-tuned box replaces a general one")
    p.add_argument("--publish-interval", type=float, default=10)
    return p.parse_args(argv)


def main() -> int:
    args = options()
    model_dir = Path(args.model) if args.model else None
    if model_dir and not (model_dir / "model.hef").is_file():
        print(f"no model.hef in {model_dir}", file=sys.stderr)
        return 1
    if not args.general and not model_dir:
        print("nothing to run: give --model, --general or both", file=sys.stderr)
        return 1

    import cv2
    import hailo_platform as hp
    from picamera2 import Picamera2

    params = hp.VDevice.create_params()
    params.scheduling_algorithm = hp.HailoSchedulingAlgorithm.ROUND_ROBIN  # two models take turns on the chip
    params.group_id = "SHARED"  # and other processes may use it too
    vdevice = hp.VDevice(params)
    general = Model(vdevice, hp, args.general, COCO) if args.general else None
    tuned = None
    if model_dir:
        tuned = Model(vdevice, hp, str(model_dir / "model.hef"), json.loads((model_dir / "labels.json").read_text()))
        print(f"fine-tuned model: {', '.join(tuned.labels)}", flush=True)

    camera = Picamera2()
    # "RGB888" gives OpenCV's order, blue first: right for drawing and JPEG; swapped for the models, which want RGB.
    camera.configure(camera.create_video_configuration(main={"size": FRAME_SIZE, "format": "RGB888"}))
    camera.start()

    latest = Latest()
    page = (Path(__file__).with_name("index.html")).read_bytes()
    server = serve(latest, args.bind, args.port, page)
    print(f"page on http://{args.bind}:{args.port}/", flush=True)
    publisher = Publisher()

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    frames, fps, window = 0, 0.0, time.monotonic()
    last_publish = time.monotonic()
    try:
        while not stop.is_set():
            bgr = camera.capture_array("main")
            h, w = bgr.shape[:2]
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            found = {}
            for key, model, threshold in (("general", general, args.score_threshold),
                                          ("tuned", tuned, args.tuned_score_threshold)):
                if model is None:
                    found[key] = []
                    continue
                square, scale, px, py = letterbox(rgb, model.size)
                found[key] = decode(model.infer(square), model.labels, model.size, scale, px, py, w, h, threshold)
            detections = merge(found["general"], found["tuned"], args.match_iou)
            draw(bgr, detections)
            ok, jpeg = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 80])
            frames += 1
            now = time.monotonic()
            if now - window >= 2:
                fps, frames, window = frames / (now - window), 0, now
            summary = {"counts": counts(detections), "fps": round(fps, 1)}
            latest.put(jpeg.tobytes() if ok else latest.jpeg, {"detections": detections, **summary})

            if args.publish_interval > 0 and now - last_publish >= args.publish_interval:
                publisher.publish("detections", summary)
                last_publish = now
    finally:
        server.shutdown()
        camera.stop()
        for model in (general, tuned):
            if model is not None:
                model.close()
        vdevice.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
