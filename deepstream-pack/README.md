# DeepStream packing test (RTX 4060 PC)

This test finds out whether a real DeepStream pipeline removes the bottleneck the L4 test hit. There, the
Python loop kept up with only 110 cameras while the GPU was 66–78% idle. Everything per frame (decoding on NVDEC,
batching, colour conversion, tracking) runs in DeepStream's C/CUDA code. Python runs once per batch of all cameras:
it packs the zone crops into canvases on the GPU, runs TensorRT, maps the boxes back to each camera and hands them
to the tracker.

The 4060 is not an L4, so the result is read as **pipeline efficiency**: how many cameras it keeps up with live,
against the detector-only ceiling on the same GPU. `run_all.py` applies that to the L4's measured detector speed
to estimate L4 cameras and cost per camera.

## What you need

- An NVIDIA driver **570 or newer** (`nvidia-smi` shows the version).
- Docker with GPU access:
  - **Linux:** Docker plus the NVIDIA Container Toolkit.
  - **Windows:** Docker Desktop with the WSL 2 engine. Then `docker run --gpus all ... nvidia-smi` works.
- About 30 GB of free disk for the image (DeepStream plus PyTorch). The first build downloads about 10–15 GB.

## Run it

From this folder:

```bash
docker build -t ds-pack .
```

Check the GPU is visible inside the container:

```bash
docker run --gpus all --rm ds-pack nvidia-smi
```

Quick smoke test, about 10 minutes (the first run also builds the TensorRT engines, about 5 more):

```bash
docker run --gpus all --rm -v "$PWD/results:/work/results" -v "$PWD/engines:/work/engines" ds-pack python3 run_all.py --quick
```

Full run, about 40–60 minutes:

```bash
docker run --gpus all --rm -v "$PWD/results:/work/results" -v "$PWD/engines:/work/engines" ds-pack python3 run_all.py
```

On Windows PowerShell, use `${PWD}` in place of `$PWD`.

Send back the `results/` folder, mainly `results/SUMMARY.md` and `results/summary.json`.

## What it runs

| Step | What | Output |
|---|---|---|
| prepare.sh | The 11 demo clips → H.264 at 25 fps and at 15 fps, main stream 1280×720 and substream 640×360 | media/ |
| bench_detector.py | Detector only, frames already on the GPU: today's full frame vs packed (same, sized), each with the PyTorch and the one-kernel packing; TensorRT FP16 | results/detector_*.json |
| ds_pack.py | Live DeepStream run at K cameras, rising until it falls behind real time (5 analysed frames a second per camera) | results/live_*.json |
| run_all.py | All of the above, plus runs without the tracker, with the old packing and with every box attached, to price each; and the L4 projection | results/SUMMARY.md |

Setups in the live ladder:
- `pipeline_only` is decode, batching and conversion with no detector. It shows the decoding limit.
- `pack_sized` and `full` run on the substream, and `pack_sized` runs on the main stream too.

A run "keeps up" when cameras average at least 97% of 5 frames a second and none drops below 4.5.

## Changes after the first PC run (10 Dec 2026)

The first run on the RTX 4060 laptop (`results/`, report in `../DeepStream-Packing-Research-Report.md`) found four
problems in `ds_pack.py`. The priority 1 fixes are in:

- **Own CUDA stream for detection.** The probe's packing, TensorRT and NMS ran on the legacy default stream, which made
  them wait behind every decoder, the converter and the tracker (3.7x slower than the detector alone).
- **The tracker gets the boxes.** Each frame the probe has looked at is marked `bInferDone = 1`, as `nvinfer` does.
  Without it NvSORT dropped every box (`tracked_share` was `None`).
- **Tracker timings for 5 fps.** A copy of the sample config with `probationAge 2` and `maxShadowTrackingAge 10`
  (0.4 s to an id, 2 s memory) is written to `engines/` (`--probation`, `--shadow` to change).
- **Real-time playback.** Looped files now play at 25 fps like cameras (`nvstreammux live-source=0`), not as fast as
  NVDEC decodes; `--pacing unpaced` gives the old behaviour. The batch wait is one frame interval (200 ms), not half.

Each result file records `pacing`, `push_timeout_ms`, `tracker_overrides` and `detect_stream`. Rerun into a new folder
so the first run stays for comparison:

```bash
python3 run_all.py --results results-fix1
```

## Priority 2 and 3 changes

- **One kernel packs every camera** (`fused_pack.py`, written in Triton, which ships with PyTorch). Before, packing
  launched 3–4 small PyTorch kernels per camera from a Python loop and refilled every canvas with grey each batch.
  Now a small table of frame addresses goes up and one launch reads each zone straight from the DeepStream surface.
  At start-up it is checked against the PyTorch packing on random frames; if Triton can't run or the check differs,
  the run falls back to PyTorch and the result file says why (`pack`, `pack_fallback`, `pack_check_max_diff`).
- **Fewer boxes handed to the tracker, mapped back without a Python loop.** Boxes are mapped to their cameras with
  array maths, and only boxes whose feet are inside the camera's zone are attached (`--attach all` for every box).
  The result file shows both `detections_per_frame` and `objects_per_frame` (attached).
- **Mixed streams** (`--stream mixed`): most cameras on the substream; the 3 cameras with the smallest zones, where
  people look smallest, on the main stream at twice the scale. One pipeline, one engine. nvstreammux scales every
  source to 1280×720, so substream cameras arrive upscaled: they keep substream detail and a quarter of the decoding.
  `--main-ids ID,ID` picks the cameras by hand.
- **15 fps cameras** (`--src-fps 15`): clips made at 15 fps, every 3rd frame analysed, for cameras set to send less;
  about 40% less decoding.
- **Finer ladder**: 40, 45, 50, 55, 60, 75, 90, 110, 130, 160, 200 cameras, stopping at the first that falls behind.
  New setups: main and sub at 15 fps, a 15 fps decode-only run, and mixed. At the best substream count, three
  extra runs price the tracker, the new packing and the zone-only boxes. The full run takes about 1.5–2 hours.

Checked on the Mac: the kernel's arithmetic, copied into NumPy, matches the PyTorch packing (largest difference
0.00003), the zone test agrees with OpenCV on 5,000 random points, and the vectorised mapping passes the
round-trip test. The Triton kernel itself has not run yet: the PC run is its first test.



- **The image won't pull** (`nvcr.io` denied): run `docker login nvcr.io`. The username is `$oauthtoken` and the password is an NGC API key. To try another DeepStream release, use `docker build --build-arg BASE=<image> -t ds-pack .`. The Python bindings in the Dockerfile are for DeepStream 8.0.
- **`cannot create nvurisrcbin`** or GStreamer errors: inside the container, run `gst-inspect-1.0 nvurisrcbin`. If it is missing, the GPU isn't reaching the container.
- **A run fails at a high camera count with a memory error:** each decoder holds frame buffers in GPU memory. An RTX 4060 has 8 GB; the 4060 Ti comes with 8 or 16 GB (`nvidia-smi` shows which, and the summary records it). That count is then this card's limit, not the pipeline's. The ladder stops there and the summary records it.
- **System memory (16 GB PC):** the container peaks at about 6–8 GB (DeepStream, PyTorch, up to 250 decoders). On Windows, Docker Desktop's WSL 2 engine gets half the PC's memory by default, about 8 GB, which can be tight. If runs die without an error, or `dmesg` in WSL shows the out-of-memory killer, give WSL more memory: put the two lines below in `C:\Users\<you>\.wslconfig`, then run `wsl --shutdown` and restart Docker Desktop. Close other large programs during the run.

  ```
  [wsl2]
  memory=12GB
  ```
- **NVDEC % is empty on Windows:** WSL doesn't report decoder use. Everything else still works.
- **One setup only:** `python3 ds_pack.py --cameras 60 --mode pack_sized --stream sub --out results/one.json`.

## Checked on the Mac (`test_mac.py`, no NVIDIA GPU needed)

- The packing is identical to the L4 test: 245,760 / 253,207 / 189,905 pixels per camera frame for full, pack_same and pack_sized.
- Layouts are valid from 11 to 250 cameras on both streams: 3,284 crops, all inside their canvases, with no overlaps.
- Boxes map back to their cameras exactly (error under 0.0001 px).
- End to end on Apple's GPU, with frames handed over the way DeepStream does (RGBA, padded rows), against each camera alone at 1280:
  - full frame: 60.1% of objects found (L4: 59.5–60.3%);
  - pack_same: 63.9% (L4: 63.3–63.8%);
  - pack_sized: 66.4% (L4: 65.3–65.5%).

The DeepStream parts (ds_pack.py, the Dockerfile) can't run on a Mac and are untested until the first PC run.
