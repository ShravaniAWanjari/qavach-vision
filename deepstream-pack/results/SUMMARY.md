# DeepStream packing test

GPU: NVIDIA GeForce RTX 4060 Laptop GPU, 581.86, 8188 MiB  (2026-12-10 08:52)

## Detector only on this GPU (TensorRT FP16, batch 16)

| stream | mode | cameras | ms per camera frame | cameras at 5 fps, 100% |
|---|---|---|---|---|
| sub | full | 11 | 1.635 | 122 |
| sub | full | 55 | 1.321 | 151 |
| sub | full | 110 | 1.155 | 173 |
| sub | full | 220 | 1.189 | 168 |
| sub | pack_same | 11 | 4.397 | 45 |
| sub | pack_same | 55 | 2.181 | 92 |
| sub | pack_same | 110 | 1.664 | 120 |
| sub | pack_same | 220 | 1.405 | 142 |
| sub | pack_sized | 11 | 5.244 | 38 |
| sub | pack_sized | 55 | 1.2 | 167 |
| sub | pack_sized | 110 | 1.137 | 176 |
| sub | pack_sized | 220 | 1.119 | 179 |
| main | full | 11 | 1.691 | 118 |
| main | full | 55 | 1.371 | 146 |
| main | full | 110 | 1.258 | 159 |
| main | full | 220 | 1.263 | 158 |
| main | pack_same | 11 | 5.173 | 39 |
| main | pack_same | 55 | 2.153 | 93 |
| main | pack_same | 110 | 1.68 | 119 |
| main | pack_same | 220 | 1.396 | 143 |
| main | pack_sized | 11 | 5.285 | 38 |
| main | pack_sized | 55 | 1.278 | 156 |
| main | pack_sized | 110 | 1.204 | 166 |
| main | pack_sized | 220 | 1.142 | 175 |

## Live DeepStream runs (real time, 5 fps analysed per camera, NvSORT tracker)

| setup | cameras | kept up | fps/camera (min) | probe busy % | GPU % | NVDEC % | CPU cores | GPU MB | error |
|---|---|---|---|---|---|---|---|---|---|
| sub/pipeline_only | 20 | True | 19.377 (19.377) | 0.0 | 15.0 | 61.3 | 3.76 | 1390 |  |
| sub/pipeline_only | 40 | True | 8.802 (8.622) | 0.0 | 15.7 | 56.5 | 3.61 | 1574 |  |
| sub/pipeline_only | 60 | False | 4.699 (4.422) | 0.0 | 16.8 | 44.3 | 3.08 | 1749 |  |
| sub/pack_sized | 20 | True | 9.911 (9.911) | 99.8 | 45.7 | 16.2 | 2.77 | 2298 |  |
| sub/pack_sized | 40 | True | 5.693 (5.689) | 93.4 | 33.1 | 18.2 | 3.0 | 2468 |  |
| sub/pack_sized | 60 | False | 3.027 (3.022) | 71.1 | 27.9 | 14.4 | 2.91 | 2579 |  |
| sub/full | 20 | True | 11.133 (11.133) | 99.5 | 35.3 | 17.9 | 2.78 | 1747 |  |
| sub/full | 40 | True | 5.23 (5.222) | 93.4 | 34.7 | 16.6 | 2.8 | 1936 |  |
| sub/full | 60 | False | 2.808 (2.8) | 73.1 | 29.4 | 13.6 | 2.41 | 2146 |  |
| main/pipeline_only | 20 | True | 17.621 (17.6) | 0.0 | 12.2 | 78.4 | 3.81 | 1797 |  |
| main/pipeline_only | 40 | True | 8.147 (7.977) | 0.0 | 13.8 | 72.6 | 3.56 | 2407 |  |
| main/pipeline_only | 60 | False | 4.18 (3.955) | 0.0 | 14.8 | 56.3 | 3.01 | 3018 |  |
| main/pack_sized | 20 | True | 9.266 (9.266) | 99.8 | 47.9 | 45.6 | 2.84 | 2762 |  |
| main/pack_sized | 40 | True | 5.12 (5.089) | 92.8 | 40.1 | 49.3 | 3.23 | 3339 |  |
| main/pack_sized | 60 | False | 2.843 (2.822) | 71.8 | 30.4 | 39.7 | 2.9 | 3881 |  |

Tracker cost at 40 cameras: CPU 3.0 cores with, 2.96 without; GPU 33.1% with, 39.7% without; tracked share None.

## Projection to the L4

```
[
 {
  "setup": "sub/pack_sized",
  "live_cameras_this_gpu": 40,
  "next_step_failed_at": 60,
  "detector_ceiling_this_gpu": 179,
  "decode_only_limit_this_gpu": 40,
  "pipeline_efficiency": 0.22,
  "limited_by_decoding_here": true,
  "cpu_cores_per_camera": 0.075,
  "l4_detector_only_cameras": 206,
  "l4_projected_cameras": 46,
  "l4_gpu_per_camera_month": 12.66,
  "cpu_per_camera_month": 2.19,
  "l4_total_per_camera_month": 14.85
 },
 {
  "setup": "sub/full",
  "live_cameras_this_gpu": 40,
  "next_step_failed_at": 60,
  "detector_ceiling_this_gpu": 168,
  "decode_only_limit_this_gpu": 40,
  "pipeline_efficiency": 0.24,
  "limited_by_decoding_here": true,
  "cpu_cores_per_camera": 0.0701,
  "l4_detector_only_cameras": 192,
  "l4_projected_cameras": 46,
  "l4_gpu_per_camera_month": 12.79,
  "cpu_per_camera_month": 2.05,
  "l4_total_per_camera_month": 14.83
 },
 {
  "setup": "main/pack_sized",
  "live_cameras_this_gpu": 40,
  "next_step_failed_at": 60,
  "detector_ceiling_this_gpu": 175,
  "decode_only_limit_this_gpu": 40,
  "pipeline_efficiency": 0.23,
  "limited_by_decoding_here": true,
  "cpu_cores_per_camera": 0.0807,
  "l4_detector_only_cameras": 205,
  "l4_projected_cameras": 47,
  "l4_gpu_per_camera_month": 12.44,
  "cpu_per_camera_month": 2.36,
  "l4_total_per_camera_month": 14.8
 }
]
```
