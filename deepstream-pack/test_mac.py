"""Mac checks for the parts of the DeepStream test that don't need an NVIDIA GPU.

1. Same packing as the L4 test: pixels per camera frame equal the L4's numbers exactly.
2. Valid layouts at 11-250 cameras, both streams: every crop placed, inside its canvas, no overlaps.
3. Mapping back: a box placed in each crop maps back to the same place in its camera's frame.
3b. The one-kernel packing (fused_pack.py) does the same arithmetic as the PyTorch packing (NumPy copy of the
    kernel vs Plan.build), and the zone test agrees with OpenCV's.
4. End to end on Apple's GPU: frames handed over the way DeepStream does (RGBA, padded rows), packed, detected,
   mapped back, then matched against each camera alone at 1280 (objects in the zone), like the L4 accuracy stage.
Run: ~/.local/share/stress-venv/bin/python test_mac.py
"""
import json, time
from pathlib import Path

import cv2, numpy as np, torch

from pack_core import CH, CW, Plan, detect, geometry

HERE = Path(__file__).resolve().parent
CAMS = json.loads((HERE / 'data' / 'cams.json').read_text())
CLIPS = HERE / 'data' / 'clips'
OUT = HERE / 'mac_results'; OUT.mkdir(exist_ok=True)
RES = {}


def native_hw():
    hw = []
    for c in CAMS:
        v = cv2.VideoCapture(str(CLIPS / c['clip'])); hw.append((int(v.get(4)), int(v.get(3))))
    return hw


def t_same_as_l4(hw):
    want = {'full': 245760, 'pack_same': 253207, 'pack_sized': 189905}   # colab-pack-l4/results/results.json, acc stage
    got = {m: round(Plan(len(CAMS), m, CAMS, hw).pixels / len(CAMS)) for m in want}
    assert got == want, (got, want)
    return got


def t_layouts():
    n = 0
    for hw in ([(720, 1280)] * len(CAMS), [(360, 640)] * len(CAMS)):
        for mode in ('pack_same', 'pack_sized'):
            for k in (11, 20, 60, 110, 150, 220, 250):
                pl = Plan(k, mode, CAMS, hw)
                occ = {}
                for it in pl.items:
                    ci, px, py = it['place']; w, h = it['size']
                    assert 0 <= px and px + w <= CW and 0 <= py and py + h <= CH, it
                    assert 0 <= ci < pl.n_img
                    m = occ.setdefault(ci, np.zeros((CH, CW), np.uint8)); assert m[py:py + h, px:px + w].max() == 0, 'overlap'
                    m[py:py + h, px:px + w] = 1; n += 1
    return {'crops_checked': n}


def t_roundtrip():
    worst = 0
    for hw in ([(720, 1280)] * len(CAMS), [(360, 640)] * len(CAMS)):
        for mode in ('full', 'pack_same', 'pack_sized'):
            pl = Plan(110, mode, CAMS, hw); rows, truth = [], []
            for j, it in enumerate(pl.items):
                ci, px, py = it['place']; w, h = it['size']; s = it['s']; bx, by = it['box'][:2]
                cx1, cy1, cx2, cy2 = px + 0.3 * w, py + 0.3 * h, px + 0.6 * w, py + 0.7 * h
                rows.append([cx1, cy1, cx2, cy2, 0.9, 0, ci])
                truth.append(((cx1 - px) / s + bx, (cy1 - py) / s + by, (cx2 - px) / s + bx, (cy2 - py) / s + by))
            per = pl.to_cameras(torch.tensor(rows))
            for j in range(pl.k):
                assert len(per[j]) == 1, (mode, j, per[j])
                worst = max(worst, max(abs(a - b) for a, b in zip(per[j][0][:4], truth[j])))
    assert worst < 1e-3, worst
    return {'max_error_px': worst}


def t_fused_math():
    from fused_pack import emulate
    worst = 0
    for hw, ch in (((720, 1280), 4), ((360, 640), 3)):
        for mode in ('full', 'pack_same', 'pack_sized'):
            pl = Plan(23, mode, CAMS, [hw] * len(CAMS)); rng = np.random.default_rng(1)
            fr = [None if j == 7 else rng.integers(0, 256, (hw[0], hw[1], ch), dtype=np.uint8) for j in range(pl.k)]
            ref = pl.build([None if f is None else torch.from_numpy(f) for f in fr], 'cpu').numpy()
            worst = max(worst, float(np.abs(emulate(pl, fr) - ref).max()))
    assert worst < 1e-3, worst
    pl = Plan(11, 'pack_sized', CAMS, [(720, 1280)] * len(CAMS)); rng = np.random.default_rng(2)
    j = rng.integers(0, 11, 5000); xy = rng.uniform([0, 0], [1280, 720], (5000, 2))
    got = pl.feet_in_zone(j, np.c_[xy[:, 0] - 5, xy[:, 1] - 40, xy[:, 0] + 5, xy[:, 1]])
    want = np.array([cv2.pointPolygonTest(pl.items[a]['pts'], (float(x), float(y)), False) > 0 for a, (x, y) in zip(j, xy)])
    return {'max_diff_vs_pytorch_packing': worst, 'zone_test_agreement': float((got == want).mean())}


def iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0, min(a[3], b[3]) - max(a[1], b[1])); i = ix * iy
    return i / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - i + 1e-9)


def in_zone(pts, d): return cv2.pointPolygonTest(pts, (float((d[0] + d[2]) / 2), float(d[3])), False) >= 0


def as_deepstream(rgb, dev):
    """RGBA with each row padded to a 512-byte pitch, like an NvBufSurface; returns a strided H x W x 4 view."""
    h, w, _ = rgb.shape; pitch = (w * 4 + 511) // 512 * 512
    buf = torch.zeros((h, pitch), dtype=torch.uint8, device=dev)
    v = buf[:, :w * 4].view(h, w, 4); v[..., :3] = torch.from_numpy(rgb).to(dev); v[..., 3] = 255
    assert v.stride() == (pitch, 4, 1)
    return v


def t_end_to_end(hw, n_frames=6):
    from ultralytics import YOLO
    dev = 'mps' if torch.backends.mps.is_available() else 'cpu'
    net = YOLO(str(HERE / 'data' / 'yolo11s.pt')).model.to(dev).float().eval()
    fwd = lambda x: net(x)
    bank = []
    for c in CAMS:
        cap = cv2.VideoCapture(str(CLIPS / c['clip'])); tot = int(cap.get(7)); fs = []
        for i in np.linspace(0, tot - 1, n_frames).astype(int):
            cap.set(1, int(i)); ok, f = cap.read(); fs.append(cv2.cvtColor(f, cv2.COLOR_BGR2RGB))
        bank.append(fs)
    K = len(CAMS); res = {}
    with torch.no_grad():
        refs = []
        for i in range(K):
            h, w = hw[i]; hh = int(np.ceil(h / 32) * 32); pts, _ = geometry(CAMS[i], w, h); row = []
            for t in range(n_frames):
                x = torch.full((1, 3, hh, w), 114 / 255, device=dev); x[0, :, :h] = torch.from_numpy(bank[i][t]).to(dev).permute(2, 0, 1).float() / 255
                d = detect(fwd, x, 1); row.append([(r[0], r[1], r[2], r[3], int(r[5]), r[4]) for r in d.tolist() if in_zone(pts, r)])
            refs.append(row)
        for mode in ('full', 'pack_same', 'pack_sized'):
            pl = Plan(K, mode, CAMS, hw); hits = []; t0 = time.time()
            for t in range(n_frames):
                frames = [as_deepstream(bank[i][t], dev) for i in range(K)]
                got = pl.to_cameras(detect(fwd, pl.build(frames, dev), 4))
                for i in range(K):
                    g = [d for d in got[i] if in_zone(geometry(CAMS[i], hw[i][1], hw[i][0])[0], d)]; used = set()
                    for r in refs[i][t]:
                        best, bj = 0, -1
                        for j, q in enumerate(g):
                            if j not in used and q[4] == r[4] and (v := iou(r, q)) > best: best, bj = v, j
                        hits.append(best >= 0.5)
                        if best >= 0.5: used.add(bj)
            res[mode] = {'objects': len(hits), 'kept_pct': round(100 * sum(hits) / max(1, len(hits)), 1),
                         'pixels_per_camera_frame': round(pl.pixels / K), 'seconds': round(time.time() - t0, 1)}
            print('  ', mode, res[mode], flush=True)
    return res


if __name__ == '__main__':
    hw = native_hw()
    for name, fn in (('same_as_l4', lambda: t_same_as_l4(hw)), ('layouts', t_layouts), ('roundtrip', t_roundtrip), ('fused_math', t_fused_math),
                     ('end_to_end_mps', lambda: t_end_to_end(hw))):
        t = time.time(); RES[name] = fn(); print(f'PASS {name} ({time.time() - t:.0f} s):', RES[name], flush=True)
    (OUT / 'results.json').write_text(json.dumps(RES, indent=1))
