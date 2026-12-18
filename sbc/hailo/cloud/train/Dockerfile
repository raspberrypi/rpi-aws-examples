# The training image (SageMaker training job): Ultralytics YOLOv8, pinned, with the COCO weights it fine-tunes from.
# Ultralytics' code and weights are AGPL-3.0; nothing of them is in this repository: pip and GitHub fetch them here.
FROM public.ecr.aws/docker/library/python:3.11-slim-bookworm

# torch from PyPI carries its own CUDA libraries; SageMaker's GPU hosts provide the driver.
RUN pip install --no-cache-dir "torch==2.4.1" "torchvision==0.19.1" \
    "ultralytics==8.4.175" "onnx==1.23.2" "onnxslim==0.1.98" "onnxruntime==1.31.0" "pyyaml>=6,<7" \
 && pip uninstall -y opencv-python && pip install --no-cache-dir "opencv-python-headless==4.10.0.84"

# The fine-tuning starting points, checked by hash. Pinned: the compile step names this version's head nodes.
COPY fetch_weights.py /tmp/
RUN python /tmp/fetch_weights.py /opt/weights && rm /tmp/fetch_weights.py

COPY dataset.py train.py /opt/rpi-ex/
ENV PYTHONUNBUFFERED=1 YOLO_CONFIG_DIR=/tmp/ultralytics
ENTRYPOINT ["python", "/opt/rpi-ex/train.py"]
