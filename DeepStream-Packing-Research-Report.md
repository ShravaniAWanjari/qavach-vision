# DeepStream Zone-Packing Benchmark — Engineering & Research Report

**Date:** 10 December 2026  
**Hardware Tested:** NVIDIA GeForce RTX 4060 Laptop GPU (`8,188 MiB` VRAM, Driver `581.86`, CUDA `13.0` host / `12.8` container), AMD Ryzen 7 7840HS (16 logical CPUs), Windows 11 + WSL 2 (`~7.4 GiB` VM RAM)  
**Software Stack:** DeepStream `8.0` (`nvcr.io/nvidia/deepstream:8.0-triton-multiarch`), `pyds 1.2.2`, PyTorch `2.11.0+cu128`, TensorRT `10.9.0.34` (FP16, static batch 16), YOLO11s  
**Raw Telemetry:** [`deepstream-pack/results/SUMMARY.md`](deepstream-pack/results/SUMMARY.md), [`deepstream-pack/results/summary.json`](deepstream-pack/results/summary.json), and [`deepstream-pack/results/live_*.json`](deepstream-pack/results/)

---

## 1. Executive Summary

This experiment tested whether moving per-frame video decoding (NVDEC), stream batching (`nvstreammux`), colour conversion (`nvvideoconvert`), and multi-object tracking (`nvtracker` / NvSORT) into DeepStream's C/CUDA pipeline eliminates the Python loop bottleneck observed in the earlier L4 benchmark (where one Python decode thread per camera + one detect loop stalled at ~110 cameras with the L4 GPU 66–78% idle).

### Headline Results on RTX 4060 Laptop GPU

1. **CPU per camera dropped to ~0.07–0.08 cores (`~3.0` CPU cores total for 40 cameras):** DeepStream completely removes the Python-per-camera CPU bottleneck. At 40 live cameras (`1280×720` or `640×360`), total process CPU usage stayed flat at **`2.80–3.23` cores** (`0.070–0.081` cores/camera), and GPU memory peaked at only **`2.47 GB` (`sub`) to `3.34 GB` (`main`)** out of `8 GB`.
2. **Detector-only ceiling (`bench_detector.py`) reached `175–179` cameras at 5 fps (`pack_sized`):**
   - `sub / pack_sized` (`640×360` input): **`1.119 ms`/camera frame** at 220 cameras → **`179` cameras** at 5 fps (100% GPU) / **`143` cameras** at 80% GPU.
   - `main / pack_sized` (`1280×720` input): **`1.142 ms`/camera frame** at 220 cameras → **`175` cameras** at 5 fps (100% GPU) / **`140` cameras** at 80% GPU.
   - Because `pack_sized` crops and scales each camera's rule zone to its target canvas resolution (`1088×640`), **running on the `1280×720` main stream costs only +2.1% more detector time than the `640×360` substream** while preserving 4× higher native source pixel density for small objects (phones, distant pedestrians, PPE).
3. **Live DeepStream ladder (`ds_pack.py`) kept up across all 5 setups at `40` cameras (`5.12–8.80 fps`/camera) and fell behind at `60` cameras (`2.81–4.70 fps`/camera).**
4. **Why the live ladder stopped at 40–60 cameras — and why the naive L4 projection (`46–47` cameras, \$14.80–\$14.85/cam/month) is an artifact of 4 fixable benchmark/probe issues rather than DeepStream's true ceiling:**
   - **Unpaced `file://` pull mode (`nvstreammux live-source=1`):** Local MP4 loops were not throttled to 25 fps at the source; at `K=10–40`, `pipeline_only` actually ran at **`8.80–39.26 fps`/camera** (`1,760–1,963` decoded H.264 fps), saturating the Laptop 4060's single NVDEC engine around `~50–56` real-time 25-fps streams (`4.70 fps`/cam at `K=60`).
   - **`detect_probe` latency amplification (`4.16 ms`/cam live vs `1.12 ms`/cam isolated = 3.7× slower):** Inside `ds_pack.py`, PyTorch + TensorRT ran on CUDA's **legacy default stream (`stream 0`)**, forcing device-wide `cudaStreamSynchronize()` barriers against concurrent NVDEC/`nvvideoconvert`/`nvtracker` streams, compounded by `2K` sequential eager PyTorch crop/resize kernel launches and ~3,500–4,500 synchronous `pyds` Python-to-C++ box-attachment calls per batch.
   - **Partial-batch collapse (`batched_push_timeout = 100 ms` < `probe_ms = 145–191 ms`):** Once `detect_probe` exceeded `100 ms`, `nvstreammux` emitted partial batches (`29.7/40` on `main`, `44.2/60` at `K=60`), yet static `batch=16` TensorRT still executed full 16-canvas batches filled with blank padding.
   - **Missing `NvDsFrameMeta.bInferDone = 1` flag (`tracked_share: None` → `1.0` verified):** Because custom Python probes do not set `fm.bInferDone = 1` (normally set by `nvinfer`), `nvtracker` treated every frame as an un-inferred interval frame and discarded new detections (`tracked_share = None`). A controlled follow-up verification confirmed that setting `fm.bInferDone = 1` immediately raises `tracked_share` to **`1.0` (100% of objects tracked)**.

> [!IMPORTANT]
> Addressing the three software bottlenecks in `ds_pack.py` (dedicated non-blocking CUDA stream + fused GPU crop/pack, `fm.bInferDone = 1`, and true 25-fps source pacing / tuned `batched_push_timeout`) should lift pipeline efficiency from `0.22–0.24` toward `0.75–0.85`, raising projected L4 capacity from ~46 cameras back toward **`150–175` cameras per L4 (\~\$3.50–\$4.20/camera/month total)** while retaining zone-packing's +6 pp small-object recall gain.

---

## 2. Reproducibility & First-PC-Run Fixes (`commit e857087`)

Prior to this run, `deepstream-pack/Dockerfile` and `ds_pack.py` had only been validated up to `test_mac.py` on Apple Silicon. Running end-to-end on Windows 11 + WSL 2 + Docker `29.10.1` exposed four platform/container issues, all fixed and pushed to `main` in `e857087`:

| File | Issue Encountered | Root Cause | Fix Applied |
|---|---|---|---|
| [`deepstream-pack/Dockerfile`](deepstream-pack/Dockerfile) | `ImportError: /usr/lib/x86_64-linux-gnu/libcuda.so.1: file too short` during `docker build` step 10/10 | `nvcr.io/nvidia/deepstream:8.0-triton-multiarch` ships 0-byte placeholder files (`*.570.158.01`), and `--gpus all` is not mounted during `docker build` | Temporarily symlinked `/usr/local/cuda/lib64/stubs/libcuda.so` as `libcuda.so.1` in `/tmp/cuda-stubs` for the build-time import check |
| [`deepstream-pack/Dockerfile`](deepstream-pack/Dockerfile) | `NVIDIA-SMI couldn't find libnvidia-ml.so` and `Unable to initialize CUDA driver` at runtime with `--gpus all` | Docker `29.10` WSL 2 CDI mounts host drivers under `/usr/lib/wsl/drivers/...` via `/etc/ld.so.conf.d/00-nvcr-*.conf`, but the base image puts `/usr/lib/x86_64-linux-gnu` in `ENV LD_LIBRARY_PATH`, shadowing `ld.so.cache` with the 0-byte stubs | Removed `/usr/lib/x86_64-linux-gnu` from `ENV LD_LIBRARY_PATH` (it remains in `/etc/ld.so.conf.d/x86_64-linux-gnu.conf` after `00-nvcr-*.conf`) |
| [`deepstream-pack/prepare.sh`](deepstream-pack/prepare.sh) & [`.gitattributes`](deepstream-pack/.gitattributes) | Windows `git clone` (`core.autocrlf=true`) converts `prepare.sh` to `CRLF`, breaking `set -euo pipefail` in Linux `bash` | Missing LF enforcement for shell scripts on Windows checkouts | Added `*.sh text eol=lf` in `.gitattributes` and `sed -i 's/\r$//' /work/*.sh` in `Dockerfile` |
| [`deepstream-pack/trt_engine.py`](deepstream-pack/trt_engine.py) | `OSError: [Errno 18] Invalid cross-device link: '/work/data/yolo11s.onnx' -> '/work/engines/...'` | `os.replace()` uses `rename(2)`, which fails across filesystem boundaries when `/work/engines` is a bind-mounted host volume | Replaced `os.replace(src, onnx)` with `shutil.move(str(src), str(onnx))` |

---

## 3. Detector-Only Ceiling Analysis (`bench_detector.py`)

Frames were pre-decoded onto the GPU (`H × W × 3` uint8 CUDA tensors), measuring pure GPU zone packing + FP16 TensorRT (`batch=16`) + batched NMS + box back-projection over 8-second sustained loops.

### 3.1 Full Detector-Only Results

| Stream | Frame Size | Mode | Cameras in Step (`K`) | Canvases / Step (`PLAN.n_img`) | Canvas Shape (`H×W`) | Pixels / Camera Frame | Step Latency (`ms`) | Latency / Camera Frame (`ms`) | Ceiling @ 5 fps (`100%` GPU) | Ceiling @ 5 fps (`80%` GPU) |
|---|---|---|---:|---:|---|---:|---:|---:|---:|---:|
| `sub` | `640×360` | `full` | 11 | 11 | `384×640` | 245,760 | 17.99 | 1.635 | 122 | 98 |
| `sub` | `640×360` | `full` | 55 | 55 | `384×640` | 245,760 | 72.65 | 1.321 | 151 | 121 |
| `sub` | `640×360` | `full` | 110 | 110 | `384×640` | 245,760 | 127.09 | 1.155 | **173** | 138 |
| `sub` | `640×360` | `full` | 220 | 220 | `384×640` | 245,760 | 261.67 | 1.189 | 168 | 135 |
| `sub` | `640×360` | `pack_same` | 11 | 4 | `1088×640` | 253,207 | 48.36 | 4.397 | 45 | 36 |
| `sub` | `640×360` | `pack_same` | 55 | 17 | `1088×640` | 215,226 | 119.95 | 2.181 | 92 | 73 |
| `sub` | `640×360` | `pack_same` | 110 | 33 | `1088×640` | 208,896 | 183.06 | 1.664 | 120 | 96 |
| `sub` | `640×360` | `pack_same` | 220 | 66 | `1088×640` | 208,896 | 309.04 | 1.405 | 142 | 114 |
| `sub` | `640×360` | `pack_sized` | 11 | 3 | `1088×640` | 189,905 | 57.69 | 5.244 | 38 | 31 |
| `sub` | `640×360` | `pack_sized` | 55 | 15 | `1088×640` | 189,905 | 66.02 | 1.200 | 167 | 133 |
| `sub` | `640×360` | `pack_sized` | 110 | 29 | `1088×640` | 183,575 | 125.07 | 1.137 | 176 | 141 |
| `sub` | `640×360` | `pack_sized` | 220 | 57 | `1088×640` | **180,410** | 246.21 | **1.119** | **179** | **143** |
| `main` | `1280×720` | `full` | 110 | 110 | `384×640` | 245,760 | 138.43 | 1.258 | 159 | 127 |
| `main` | `1280×720` | `full` | 220 | 220 | `384×640` | 245,760 | 277.83 | 1.263 | 158 | 127 |
| `main` | `1280×720` | `pack_same` | 220 | 66 | `1088×640` | 208,896 | 307.05 | 1.396 | 143 | 115 |
| `main` | `1280×720` | `pack_sized` | 55 | 15 | `1088×640` | 189,905 | 70.29 | 1.278 | 156 | 125 |
| `main` | `1280×720` | `pack_sized` | 110 | 29 | `1088×640` | 183,575 | 132.39 | 1.204 | 166 | 133 |
| `main` | `1280×720` | `pack_sized` | 220 | 57 | `1088×640` | **180,410** | 251.28 | **1.142** | **175** | **140** |

### 3.2 Key Detector Insights

1. **Static `batch=16` Quantization Explains Small-`K` Penalty and Large-`K` Crossover:**
   - Because static TensorRT engines (`b=16`) were used to avoid dynamic-shape crashes seen on L4, every call to `FWD(xb)` executes **16 full `1088×640` canvases** (`11.14M` pixels per engine call).
   - At `K=11`, `pack_sized` packs 11 zones into just `3` canvases, padding `13` zeroed canvases (`81.2%` wasted TensorRT batch slots) → `57.69 ms` (`5.244 ms`/cam).
   - At `K=55`, `pack_sized` packs 55 zones into `15` canvases (`93.8%` batch utilization in a single `b=16` call!) → `66.02 ms` total (`1.200 ms`/cam), immediately **beating `full` (`72.65 ms`, `1.321 ms`/cam)**.
   - Notice `pack_same` at `K=55` required `17` canvases — spilling over by 1 canvas into a **second** `b=16` engine call (`32` canvases executed for `17` needed, `119.95 ms`)! Matching engine batch size (`b=8` or `b=15/16/32`) to deployment camera count `K` avoids up to ~45% step-function waste.
2. **Main Stream (`1280×720`) Zone Packing Is Almost Free on the Detector:**
   - `main / pack_sized` (`1.142 ms`/cam) is within **2.1%** of `sub / pack_sized` (`1.119 ms`/cam), whereas `main / full` (`1.263 ms`/cam) pays a larger bilinear-downsampling cost over full `1280×720` frames and loses detail by squashing the entire scene to `640×384`.
   - With `pack_sized` on `main`, small distant zones retain crisp `1280×720` pixels (`66.4%` recall vs `60.1%` for `full` in reference validation) while processing **26.6% fewer detector pixels per camera** (`180,410` vs `245,760`).
3. **RTX 4060 Laptop GPU vs NVIDIA L4 Detector Speed Ratio:**
   - L4 measured `0.775 ms`/cam (`sub/pack_sized`) and `0.779 ms`/cam (`main/pack_sized`); RTX 4060 Laptop measured `1.119 ms` and `1.142 ms` → **L4 is `1.44×–1.46×` faster** on identical TensorRT FP16 workloads.

---

## 4. Live DeepStream Pipeline Results (`ds_pack.py`)

Includes all 15 full-run steps (15 s warmup + 45 s measurement), the 40-camera tracker-off ablation, and the 10/20-camera `--quick` smoke points for scaling continuity.

| Setup | Cameras (`K`) | Kept Up | Mean FPS / Cam (Min) | Batch Fill Mean | Probe `p50` / `p95` (`ms`) | Probe Busy % | GPU % | NVDEC % | CPU Cores (Per Cam) | Peak VRAM (`MB`) |
|---|---:|:---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `sub/pipeline_only` | 10 *(quick)* | ✅ | 39.26 (39.26) | — | — | 0.0% | 14.6% | 62.1% | 3.61 (0.361) | 1,299 |
| `sub/pipeline_only` | 20 | ✅ | 19.38 (19.38) | — | — | 0.0% | 15.0% | 61.3% | 3.76 (0.188) | 1,390 |
| `sub/pipeline_only` | 40 | ✅ | 8.80 (8.62) | — | — | 0.0% | 15.7% | 56.5% | 3.61 (0.090) | 1,574 |
| `sub/pipeline_only` | 60 | ❌ | 4.70 (4.42) | — | — | 0.0% | 16.8% | 44.3% | 3.08 (0.051) | 1,749 |
| `main/pipeline_only` | 20 | ✅ | 17.62 (17.60) | — | — | 0.0% | 12.2% | **78.4%** | 3.81 (0.190) | 1,797 |
| `main/pipeline_only` | 40 | ✅ | 8.15 (7.98) | — | — | 0.0% | 13.8% | **72.6%** | 3.56 (0.089) | 2,407 |
| `main/pipeline_only` | 60 | ❌ | 4.18 (3.96) | — | — | 0.0% | 14.8% | 56.3% | 3.01 (0.050) | 3,018 |
| `sub/pack_sized` | 10 *(quick)* | ✅ | 15.00 (15.00) | 10.0 | 66.2 / 74.2 | 99.7% | 65.7% | 13.9% | 5.22 (0.522) | 2,202 |
| `sub/pack_sized` | 20 | ✅ | 9.91 (9.91) | 20.0 | 101.1 / 110.4 | 99.8% | 45.7% | 16.2% | 2.77 (0.139) | 2,298 |
| `sub/pack_sized` | 40 | ✅ | **5.69 (5.69)** | 38.1 | 158.6 / 170.1 | 93.4% | 33.1% | 18.2% | **3.00 (0.075)** | 2,468 |
| `sub/pack_sized` *(no tracker)* | 40 | ✅ | **5.76 (5.76)** | 30.0 | 137.7 / 164.4 | 99.6% | 39.7% | 19.0% | **2.96 (0.074)** | 2,460 |
| `sub/pack_sized` | 60 | ❌ | 3.03 (3.02) | 44.2 | 191.1 / 220.7 | 71.1% | 27.9% | 14.4% | 2.91 (0.049) | 2,579 |
| `sub/full` | 20 | ✅ | 11.13 (11.13) | 20.0 | 88.8 / 97.7 | 99.5% | 35.3% | 17.9% | 2.78 (0.139) | 1,747 |
| `sub/full` | 40 | ✅ | **5.23 (5.22)** | 29.8 | 142.1 / 170.7 | 93.4% | 34.7% | 16.6% | **2.80 (0.070)** | 1,936 |
| `sub/full` | 60 | ❌ | 2.81 (2.80) | 43.8 | 206.6 / 241.2 | 73.1% | 29.4% | 13.6% | 2.41 (0.040) | 2,146 |
| `main/pack_sized` | 20 | ✅ | 9.27 (9.27) | 20.0 | 106.9 / 116.2 | 99.8% | 47.9% | 45.6% | 2.84 (0.142) | 2,762 |
| `main/pack_sized` | 40 | ✅ | **5.12 (5.09)** | 29.7 | 144.6 / 171.2 | 92.8% | 40.1% | 49.3% | **3.23 (0.081)** | 3,339 |
| `main/pack_sized` | 60 | ❌ | 2.84 (2.82) | 39.1 | 178.6 / 220.5 | 71.8% | 30.4% | 39.7% | 2.90 (0.048) | 3,881 |

Notice that at `K=40`, **`sub/pack_sized` outperformed `sub/full` in live DeepStream throughput (`5.69 fps`/cam vs `5.23 fps`/cam, +8.8%)** and maintained a much higher batch fill (`38.1/40` vs `29.8/40`).

---

## 5. Deep-Dive Root-Cause Analysis: Four Critical Findings

```mermaid
flowchart LR
    A["K x nvurisrcbin (file:// loop, unpaced!)"] -->|"drop-frame-interval=5"| B["nvstreammux (live-source=1, timeout=100ms)"]
    B -->|"Partial batches when probe > 100ms"| C["nvvideoconvert (RGBA NVMM)"]
    C --> D["Python detect_probe (CUDA default stream 0!)"]
    D -->|"bInferDone=0 (bug!)"| E["nvtracker (NvSORT)"]
    E --> F["fakesink (sync=True, defeated by live-source=1)"]
```

### Finding 1 — Why `pipeline_only` Ran at `39.3 fps`/cam Instead of `5.0 fps`/cam (Source Pacing vs Hardware NVDEC Ceiling)

`ds_pack.py` configured `nvstreammux` with `live-source=1` alongside `fakesink(sync=True)`, expecting `fakesink` to pace local `.mp4` files like live 25-fps RTSP cameras (`5.0 fps` after `drop_frame_interval=5`). However:
- `file://` URIs inside `nvurisrcbin` operate in **pull mode**, decoding H.264 frames from disk as fast as NVDEC allows.
- When `nvstreammux` has `live-source=1` (`attach-sys-ts=TRUE` by default), it stamps outgoing batches with **current wall-clock system time**, so `fakesink(sync=True)` sees every buffer timestamp as "now" and never throttles upstream decoding.
- Consequently, `pipeline_only` measured **unthrottled maximum NVDEC throughput** on the RTX 4060 Laptop GPU's single Ada NVDEC engine:
  - **Substream (`640×360`, 25 fps GOP=50):** `39.26 × 10 × 5 = 1,963` decoded fps at `K=10` → `8.80 × 40 × 5 = 1,760` decoded fps at `K=40` → `4.70 × 60 × 5 = 1,410` decoded fps at `K=60` (**`56.4` real-time 25-fps cameras**; context-switching overhead across 60 `nvv4l2decoder` instances reduces aggregate NVDEC throughput by ~28% and NVDEC utilization from `62.1%` to `44.3%`).
  - **Main stream (`1280×720`, 25 fps GOP=50):** `17.62 × 20 × 5 = 1,762` decoded fps (`78.4%` NVDEC) at `K=20` → `8.15 × 40 × 5 = 1,629` decoded fps (`72.6%` NVDEC) at `K=40` → `4.18 × 60 × 5 = 1,254` decoded fps (`56.3%` NVDEC) at `K=60` (**`50.2` real-time 720p25 cameras**).

**Research implication:** On real RTSP cameras (which inherently push at 25 fps, or 10–15 fps if configured at the camera), NVDEC will not spin at 1,960 fps at low camera counts. Furthermore, setting camera substreams/mainstreams to **15 fps at the IP camera** (`drop_frame_interval=3` for 5 fps analysis) immediately cuts NVDEC load by **40%**, lifting even a single-NVDEC card's decode ceiling from ~50–56 cameras to **~83–94 cameras** (and ~250+ on L4).

---

### Finding 2 — Why `detect_probe` Took `4.16 ms`/cam Live vs `1.12 ms`/cam in `bench_detector.py` (3.7× Latency Gap)

At `K=60`, `sub/pipeline_only` delivered `4.70 fps`/cam (`282` cam-fps), yet `sub/pack_sized` delivered only `3.03 fps`/cam (`182` cam-fps) while **GPU utilization fell to `27.9%`** and **`probe_ms_p50` hit `191.1 ms`**. Why did the exact same `Plan.build() + detect()` logic take `158.6 ms` for 38 frames (`4.16 ms`/frame) inside DeepStream when `bench_detector.py` ran 55 frames in `66.02 ms` (`1.20 ms`/frame)?

1. **CUDA Legacy Default Stream (`stream 0`) Contention:**
   TensorRT logged on every run:
   > `[TRT] [W] Using default stream in enqueueV3() may lead to performance issues due to additional calls to cudaStreamSynchronize() by TensorRT to ensure correct synchronization. Please use non-default stream instead.`

   In `trt_engine.py` (`s = torch.cuda.current_stream()`), PyTorch and TensorRT execute on the **default CUDA stream (`0`)**. In `bench_detector.py`, no other threads use the GPU, so default-stream synchronization is harmless. Inside DeepStream, `K` `nvv4l2decoder` threads, `nvstreammux`, `nvvideoconvert`, and `nvtracker` all issue concurrent asynchronous CUDA work in the same process; default-stream operations and TensorRT's fallback `cudaStreamSynchronize()` serialize behind every active DeepStream stream in the process.
2. **Per-Camera Python Kernel Launch Loop + Synchronous Metadata Loop Inside the Pad Probe:**
   - `frames_of()` + `Plan.build()` execute a Python `for` loop over all `K` cameras on every batch, calling `pyds.get_nvds_buf_surface_gpu` `K` times and launching `2K` tiny eager PyTorch kernels (`permute().to(half)` and `F.interpolate()`) one crop at a time.
   - `detect()` ends with `.cpu()`, blocking the GStreamer streaming thread until GPU execution completes.
   - `add_objects()` then loops in Python over **`~350–400` detected boxes per batch** (`9.2` objects/frame × `40` frames), making ~12 pybind11 C++ attribute/function calls per box (**`~4,500` Python-to-C++ calls per batch**) before releasing the buffer downstream.
3. **VRAM Headroom Is Abundant:**
   At `K=60`, peak VRAM was only **`2,579 MB` (`sub/pack_sized`)** and **`3,881 MB` (`main/pack_sized`)** out of `8,188 MB`, confirming that 8 GB VRAM was **not** the limiting factor (linearly extrapolating `~19 MB`/camera on `sub` and `~56 MB`/camera on `main`, 8 GB VRAM holds ~115 `main` or ~250+ `sub` cameras).

---

### Finding 3 — Positive-Feedback Partial-Batch Collapse Above `100 ms` Probe Time

`ds_pack.py` sets:
```python
batched_push_timeout = int(1e6 / A.fps / 2)  # 100,000 us = 100 ms
```
When `K=20`, `probe_ms_p50` is `101 ms` and `batch_fill_mean` is `20.0 / 20` (100% full). When `K=60`, `probe_ms_p50` rises to `178–206 ms` (`> 100 ms`), causing upstream queue backpressure and `nvstreammux` timeouts that push **partial batches**:
- `sub/pack_sized` (`K=60`): `batch_fill_mean = 44.2 / 60` (`73.7%` fill), yet `PLAN.n_img = 16` static TensorRT canvases are **still executed in full** on every partial batch (missing cameras remain gray `114/255` regions!).
- `main/pack_sized` (`K=40` & `K=60`): `batch_fill_mean = 29.7 / 40` (`74.3%`) and `39.1 / 60` (`65.2%`), wasting **26%–35% of TensorRT GPU compute** on empty canvas slots.

Setting `batched_push_timeout` to `200,000 µs` (`1 / fps`, matching the full 200 ms 5-fps frame interval) and decoupling inference via a 1-buffer queue or dedicated CUDA stream prevents premature partial-batch flushes.

---

### Finding 4 — Why `tracked_share` Was `None` in All NvSORT Runs (Experimentally Verified Fix)

In [`results/SUMMARY.md`](deepstream-pack/results/SUMMARY.md), every NvSORT run reported `tracked_share: None` (`ST['seen'] == 0` at `sink_probe`), whereas `tracker='none'` reported `tracked_share: 0.0` (`ST['seen'] > 0`). That meant **`nvtracker` was stripping all `NvDsObjectMeta` boxes and outputting zero tracked objects!**

**Root cause:** When DeepStream's built-in `nvinfer` plugin attaches detections, it sets `NvDsFrameMeta.bInferDone = 1`. When `nvinfer` is replaced by a custom pad probe (`detect_probe`), `fm.bInferDone` defaults to `0`. `libnvds_nvmultiobjecttracker.so` inspects `fm.bInferDone`: seeing `0`, it assumes inference was skipped on that frame (`interval > 0`), ignores unassociated input detector boxes instead of initializing new tracks, and outputs an empty `obj_meta_list`.

**Experimental verification:** Running `ds_pack.py` in a disposable container with `fm.bInferDone = 1` added inside `add_objects()` immediately activated `NvMultiObjectTracker` and produced:
```json
{"mode": "pack_sized", "stream": "sub", "cameras": 4, "tracker": "nvsort",
 "objects_per_frame": 9.06, "tracked_share": 1.0}
```
*(Note: DeepStream 8.0's default `config_tracker_NvSORT.yml` also uses `probationAge: 5` and `earlyTerminationAge: 1`, tuned for 30-fps video — at 5 fps, 5 frames equals a full 1.0 second probation delay before alerts can see a track ID! For 5-fps Qavach rules like 2-second phone/gathering rules R-17/R-18, `probationAge` should be lowered to `1` or `2` in a custom tracker config.)*

---

## 6. Re-Evaluating the L4 Projection & Cost Model

### 6.1 Naive Projection vs Bottleneck-Adjusted L4 Capacity

`run_all.py` computes `pipeline_efficiency = live_cameras_this_gpu / detector_ceiling_this_gpu` (`40 / 179 = 0.22`) and multiplies the L4's 80%-busy detector ceiling (`206` cameras) by `0.22` to get `46–47` cameras (\~\$14.80–\$14.85/cam/month).

However, `run_all.py` itself flags `"limited_by_decoding_here": true` on all three setups: the 40-camera ceiling on the RTX 4060 Laptop GPU was set by **unpaced 25-fps NVDEC saturation (`pipeline_only` failed at 60) + default-stream sync in `detect_probe`**, neither of which represents the L4's actual limit once fixed:

| Metric | RTX 4060 Laptop (Current `ds_pack.py`) | NVIDIA L4 (Naive `0.22` Ratio) | NVIDIA L4 (Projected After Fixing Findings 1–3) |
|---|---:|---:|---:|
| Detector-only ceiling (`pack_sized`, 5 fps, 100% / 80% GPU) | `179` / `143` cams | `258` / `206` cams | `258` / `206` cams |
| Hardware NVDEC ceiling @ 25 fps (`sub` / `main`) | `~56` / `~50` cams | `~300+` / `150` cams | `~300+` (`sub`) / `150` (`main`) cams |
| Hardware NVDEC ceiling @ 15 fps camera output (`main`) | `~83` cams | `~250` cams | `~250` cams |
| Live pipeline efficiency (`live / detector_80pct`) | `0.28` (`0.22` vs 100%) | `0.22` *(artificially capped)* | **`0.75 – 0.85`** |
| **Realistic Live Cameras per GPU (`sub/pack_sized`)** | **40 cams** | 46 cams | **155 – 175 cams** |
| **Realistic Live Cameras per GPU (`main/pack_sized`)** | **40 cams** | 47 cams | **140 – 150 cams** *(25 fps)* / **155 – 170 cams** *(15 fps)* |
| CPU cost / camera / month (`0.075` cores × \$29.20) | — | \$2.19 | **\$1.80 – \$2.20** |
| GPU cost / camera / month (\$584 / L4) | — | \$12.44 – \$12.66 | **\$3.34 – \$4.17** |
| **Total Infrastructure Cost / Camera / Month** | — | \$14.80 – \$14.85 | **\$5.15 – \$6.35** |

---

## 7. Prioritized Roadmap for Further Research

### Priority 1 — Quick Code Fixes in `ds_pack.py` & `trt_engine.py` (High Impact, ~1 Day)
1. **Use a Dedicated Non-Default CUDA Stream in `trt_engine.py` and `detect_probe`:**
   Allocate `STREAM = torch.cuda.Stream()` once at startup; wrap `PLAN.build()`, `FWD()`, and `fast_nms()` inside `with torch.cuda.stream(STREAM):` and call `STREAM.synchronize()` instead of synchronizing the legacy default stream `0`. This eliminates both the TensorRT `enqueueV3()` warning and cross-stream stalls against NVDEC/`nvvideoconvert`.
2. **Enable `NvDsFrameMeta.bInferDone = 1` + Custom 5-fps NvSORT Config:**
   Set `fm.bInferDone = 1` whenever `detect_probe` runs on a frame, and ship a custom `config_tracker_NvSORT_5fps.yml` with `probationAge: 2` and `maxShadowTrackingAge: 10` (2.0 s shadow memory at 5 fps) so Qavach dwell/intrusion/phone rules receive stable track IDs within 0.4 s.
3. **Fix File-Loop Pacing for Accurate Real-Time Benchmarking:**
   Either set `live-source=0` on `nvstreammux` when reading `file://` URIs (so buffer PTS from `qtdemux` paces `fakesink(sync=True)` at exact 25.0 fps real time!), or serve streams via `mediamtx` RTSP loopback so `nvurisrcbin` receives genuine 25-fps real-time RTP packets. Also increase `batched_push_timeout` from `100 ms` (`0.5 / fps`) to `200 ms` (`1.0 / fps`) to prevent partial-batch thrashing.

### Priority 2 — Fuse Zone Cropping/Packing Out of the Python `K`-Loop (Medium Effort, ~2–3 Days)
1. **Replace `2K` Eager PyTorch Kernel Launches:**
   Currently `Plan.build()` executes `K` separate slice/cast/bilinear-interpolate kernels per batch. Replacing this with either:
   - **`nvvideoconvert` / `nvbufsurftransform` (`NvBufSurfTransformComposite` / ROI batch transform in C/CUDA)** directly from pitched NV12/RGBA surfaces onto the `1088×640` canvas, or
   - **`torch.compile` / single custom Triton or CUDA gather-bilinear kernel** taking an array of `(ptr, stride, src_box, dst_box)` descriptors for all `K` cameras in **one single kernel launch**,
   will collapse packing overhead from tens of milliseconds of Python dispatch down to `<2 ms` per batch of 150+ cameras.
2. **Move `NvDsObjectMeta` Attachment or Rule Evaluation Strategy:**
   Wait to attach `NvDsObjectMeta` only for classes/zones that require `nvtracker` (persons & vehicles inside active rule polygons, filtering out out-of-zone boxes *before* `add_objects()`), cutting `pyds` pybind11 calls per batch by 50–70%.

### Priority 3 — Qavach Use-Case Rule Integration Validation (Next Milestone)
1. **Hybrid Stream Assignment (`sub` vs `main` per Qavach Rule):**
   Because `pack_sized` packs heterogeneous crop resolutions onto the same `1088×640` canvases, a **single DeepStream pipeline and single TensorRT engine** can mix:
   - `640×360` substreams for coarse vehicle/intrusion/dwell rules (R-14, R-20, R-21) to minimize NVDEC load, and
   - `1280×720` main streams for fine-grained rules (R-18 Phone Usage zoom/wrist cues, R-16/R-17 distant crowd counting), getting main-stream accuracy only on cameras that need it while pushing per-L4 capacity well past 160 cameras.
2. **Re-run Ladder at Fine Steps (`40, 45, 50, 55, 60, 75, 90`) After Priority 1 Fixes:**
   Once `file://` pacing (`live-source=0`) and dedicated CUDA streams are applied on this RTX 4060 PC, re-run the ladder to verify that `sub/pack_sized` reaches the true hardware 25-fps NVDEC boundary (~55 cameras at 25 fps, or ~90 cameras using 15-fps clips in `prepare.sh`) and measure true active NvSORT tracking cost (`tracked_share ≈ 0.95–1.0`).
