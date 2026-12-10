"""Detector-only ceiling on this GPU: frames already on the GPU, packing + TensorRT + NMS + mapping back, flat out.

Same measurement as the L4 'detect_trt' stage (L4: pack_sized 0.779 ms per camera frame, full 0.834 ms), so the
ratio between the two GPUs is known, and the live DeepStream result can be compared with this ceiling.
Usage: python3 bench_detector.py --stream sub --out results/detector_sub.json
"""
import argparse, json, statistics, time
from pathlib import Path

import cv2, numpy as np, torch

from pack_core import Plan, detect
import fused_pack
from trt_engine import Engine, build

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument('--stream', default='sub', choices=['main', 'sub'])
ap.add_argument('--modes', default='full,pack_same,pack_sized')
ap.add_argument('--cameras', default='11,55,110,220')
ap.add_argument('--seconds', type=float, default=8)
ap.add_argument('--batch', type=int, default=16)
ap.add_argument('--packs', default='torch,fused', help='packing: torch (per camera, Python loop), fused (one kernel)')
ap.add_argument('--out', required=True)
A = ap.parse_args()

CAMS = json.loads((HERE / 'data' / 'cams.json').read_text())
FPS, PLAN_BUSY = 5, 0.8


def frames(stream, n=8):
    """n frames per demo camera, decoded once, kept on the GPU as H x W x 3 RGB uint8."""
    out, hw = [], []
    for c in CAMS:
        cap = cv2.VideoCapture(str(HERE / 'media' / stream / c['clip'])); total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fs = []
        for i in np.linspace(0, total - 1, n).astype(int):
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(i)); ok, f = cap.read()
            if ok: fs.append(torch.from_numpy(cv2.cvtColor(f, cv2.COLOR_BGR2RGB)).cuda())
        out.append(fs); hw.append(fs[0].shape[:2])
    return out, hw


def main():
    bank, hw = frames(A.stream); rows = []
    engines = {}
    for mode in A.modes.split(','):
        for k in [int(v) for v in A.cameras.split(',')]:
          pl = Plan(k, mode, CAMS, hw, ref_w=1280)
          if pl.shape not in engines: engines[pl.shape] = Engine(build(HERE / 'data' / 'yolo11s.pt', *pl.shape, A.batch, HERE / 'engines'))
          fwd = engines[pl.shape]
          at = lambda t: [bank[j % len(CAMS)][(t + j // len(CAMS)) % len(bank[0])] for j in range(k)]
          for impl in A.packs.split(','):
            extra = {}
            canvas = fused_pack.fill_canvas(torch.empty((pl.n_img, 3) + pl.shape, device='cuda', dtype=torch.half))
            if impl == 'fused':
                try:
                    pk = fused_pack.FusedPacker(pl)
                    ref = pl.build(at(0), 'cuda')
                    pk([fused_pack.desc(f) for f in at(0)], canvas); torch.cuda.synchronize()
                    extra['pack_check_max_diff'] = round(float((canvas.float() - ref.float()).abs().max()), 6)
                except Exception as e:
                    r = {'stream': A.stream, 'mode': mode, 'cameras_in_step': k, 'pack_impl': impl, 'error': repr(e)[:300]}
                    print(json.dumps(r), flush=True); rows.append(r); continue
                pack = lambda fr: pk([fused_pack.desc(f) for f in fr], canvas)
            else:
                pack = lambda fr: pl.build(fr, 'cuda', canvas)
            for t in range(3): pl.to_cameras(detect(fwd, pack(at(t)), A.batch))
            torch.cuda.synchronize(); n = 0; a = time.perf_counter()
            while time.perf_counter() - a < A.seconds:
                pl.to_cameras(detect(fwd, pack(at(n)), A.batch)); n += 1
            dt = time.perf_counter() - a; per = dt / (n * k)
            r = {'stream': A.stream, 'mode': mode, 'pack_impl': impl, **extra, 'cameras_in_step': k, 'detector_images_per_step': pl.n_img,
                 'image_shape': list(pl.shape), 'pixels_per_camera_frame': round(pl.pixels / k),
                 'ms_per_step': round(1000 * dt / n, 2), 'ms_per_camera_frame': round(1000 * per, 3),
                 'cameras_at_5fps_100pct': round(1 / (FPS * per)), 'cameras_at_5fps_80pct': round(PLAN_BUSY / (FPS * per))}
            print(json.dumps(r), flush=True); rows.append(r)
    Path(A.out).parent.mkdir(parents=True, exist_ok=True)
    Path(A.out).write_text(json.dumps({'gpu': torch.cuda.get_device_name(0), 'rows': rows}, indent=1))


if __name__ == '__main__':
    main()
