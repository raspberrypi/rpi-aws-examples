# The compiler image (SageMaker processing job): Hailo's Dataflow Compiler (DFC) and Model Zoo.
# The DFC wheel is the account owner's own download from the Hailo Developer Zone, under their licence. It is not
# in this repository: CodeBuild copies it from the account's bucket into this build. Keep the image private.
FROM public.ecr.aws/docker/library/python:3.11-slim-bookworm

ARG DFC_WHEEL
# pygraphviz (a DFC dependency) builds against Graphviz's headers; git fetches the Model Zoo.
RUN apt-get update && apt-get install -y --no-install-recommends git build-essential graphviz graphviz-dev \
      libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
# The DFC's torch, CPU-only (compiling needs no GPU), so that pip does not fetch CUDA's libraries.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu "torch==2.9.1" "torchvision==0.24.1"
COPY ${DFC_WHEEL} /tmp/
RUN pip install --no-cache-dir "/tmp/${DFC_WHEEL}" && rm "/tmp/${DFC_WHEEL}"
# The Model Zoo at the tag matching the DFC's version (5.4.0 -> v5.4.0); the DFC's numpy pin kept.
RUN version=$(echo "$DFC_WHEEL" | sed -n 's/^hailo_dataflow_compiler-\([0-9.]*\)-.*/\1/p') \
 && test -n "$version" \
 && git clone --depth 1 --branch "v$version" https://github.com/hailo-ai/hailo_model_zoo /opt/hailo_model_zoo \
 && pip install --no-cache-dir -e /opt/hailo_model_zoo \
 && (pip uninstall -y opencv-python || true) \
 && pip install --no-cache-dir "opencv-python-headless<4.12" "numpy==1.26.4" \
 && echo "$version" > /opt/dfc-version

COPY compile.py /opt/rpi-ex/
# The DFC reads USER, which a container does not set.
ENV PYTHONUNBUFFERED=1 USER=root
WORKDIR /tmp
ENTRYPOINT ["python", "/opt/rpi-ex/compile.py"]
