# DeepStream 8.0 (Ubuntu 24.04, CUDA 12.8, TensorRT 10.x, Python 3.12). Needs an NVIDIA driver >= 570 on the host.
ARG BASE=nvcr.io/nvidia/deepstream:8.0-triton-multiarch
FROM ${BASE}

ENV DEBIAN_FRONTEND=noninteractive PIP_BREAK_SYSTEM_PACKAGES=1 PIP_NO_CACHE_DIR=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3-pip python3-dev python3-gi python3-gst-1.0 gir1.2-gstreamer-1.0 \
      gstreamer1.0-plugins-good gstreamer1.0-plugins-bad ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
# Extra GStreamer pieces DeepStream images leave out for licensing (safe to fail if already present)
RUN /opt/nvidia/deepstream/deepstream/user_additional_install.sh || true

# DeepStream Python bindings for DeepStream 8.0
RUN pip3 install https://github.com/NVIDIA-AI-IOT/deepstream_python_apps/releases/download/v1.2.2/pyds-1.2.2-cp312-cp312-linux_x86_64.whl
# PyTorch (GPU packing, NMS) and the export/monitoring tools
RUN pip3 install torch torchvision --index-url https://download.pytorch.org/whl/cu128
RUN pip3 install ultralytics onnx onnxslim nvidia-ml-py psutil
# TensorRT Python bindings matching the image's TensorRT, if the image has none
RUN python3 -c "import tensorrt" 2>/dev/null || { \
      v=$(dpkg-query -W -f='${Version}' libnvinfer10 2>/dev/null | cut -d- -f1 | cut -d+ -f1); \
      pip3 install "tensorrt-cu12==${v}" || pip3 install tensorrt-cu12; }

WORKDIR /work
COPY . /work
RUN sed -i 's/\r$//' /work/*.sh \
    && mkdir -p /tmp/cuda-stubs && ln -s /usr/local/cuda/lib64/stubs/libcuda.so /tmp/cuda-stubs/libcuda.so.1 \
    && LD_LIBRARY_PATH=/tmp/cuda-stubs:${LD_LIBRARY_PATH} python3 -c "import pyds, torch, tensorrt, ultralytics; print('pyds ok, torch', torch.__version__, 'tensorrt', tensorrt.__version__)" \
    && rm -rf /tmp/cuda-stubs
# Omit /usr/lib/x86_64-linux-gnu from LD_LIBRARY_PATH so the base image's 0-byte driver stubs don't shadow CDI/WSL driver mounts in ld.so.cache
ENV LD_LIBRARY_PATH=/opt/tritonserver/lib:/usr/src/tensorrt/lib:/opt/riva/lib:/usr/local/cuda-12/lib64:/opt/hpcx/ucc/lib/:/opt/hpcx/ucx/lib/:/usr/local/cuda/compat/lib:/usr/local/nvidia/lib:/usr/local/nvidia/lib64:/.local/lib
CMD ["python3", "run_all.py"]
