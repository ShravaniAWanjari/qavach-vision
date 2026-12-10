"""Zone packing shared by the DeepStream app, the detector-only benchmark and the Mac test.

Same geometry as colab-pack-l4/bench_pack_l4.py (the L4 test), so results compare directly:
each camera's rule zone (+25% of frame height above for bodies, 4% at the sides) is cropped, scaled
("pack_same": 640 px per 1280 px of frame; "pack_sized": the camera's own scale) and shelf-packed into
fixed 640 x 1088 canvases. "full" is today's way: each whole frame at 640 wide in a 640 x 384 image.
Works on any torch device (cuda, mps, cpu).
"""
import numpy as np
import torch
import torch.nn.functional as F
import torchvision

CW, CH = 640, 1088                 # packed canvas (stride 32)
FW, FH = 640, 384                  # 'full' image
TOP_PAD, SIDE_PAD, GAP = 0.25, 0.04, 4
KEEP_CLASSES = (0, 1, 2, 3, 5, 7)  # person, bicycle, car, motorcycle, bus, truck
MODES = ('full', 'pack_same', 'pack_sized')


def geometry(cam, w, h):
    pts = np.array([[x / 100 * w, y / 100 * h] for x, y in cam['zone']], np.float32)
    x1, y1 = pts.min(0); x2, y2 = pts.max(0)
    box = [max(0, x1 - SIDE_PAD * w), max(0, y1 - TOP_PAD * h), min(w, x2 + SIDE_PAD * w), min(h, y2 + SIDE_PAD * h)]
    return pts, [int(round(v)) for v in box]


def shelf_pack(sizes, cw=CW, ch=CH):
    """sizes: list of (w, h). Returns placements (canvas, x, y) and the canvas count."""
    order = sorted(range(len(sizes)), key=lambda i: -sizes[i][1]); place = [None] * len(sizes); canv = []
    for i in order:
        w, h = sizes[i]; done = False
        for ci, shelves in enumerate(canv):
            for sh in shelves:
                if h <= sh[1] and sh[2] + w <= cw: place[i] = (ci, sh[2], sh[0]); sh[2] += w + GAP; done = True; break
            if done: break
            top = shelves[-1][0] + shelves[-1][1] + GAP
            if top + h <= ch: shelves.append([top, h, w + GAP]); place[i] = (ci, 0, top); done = True; break
        if not done: canv.append([[0, h, w + GAP]]); place[i] = (len(canv) - 1, 0, 0)
    return place, len(canv)


class Plan:
    """K cameras (camera j = demo camera j % len(cams)); frame_hw[j % len(cams)] = (h, w) of that camera's frames.
    `ref_w` is the frame width the per-camera scales were set for (1280 = main stream)."""

    def __init__(self, k, mode, cams, frame_hw, ref_w=1280):
        assert mode in MODES, mode
        self.k, self.mode, self.items = k, mode, []
        for j in range(k):
            c = cams[j % len(cams)]; h, w = frame_hw[j % len(cams)]; pts, box = geometry(c, w, h)
            s = {'full': 0.5, 'pack_same': 0.5, 'pack_sized': c['scale_sized_mac']}[mode] * ref_w / w
            if mode == 'full': box = [0, 0, w, h]; s = FW / w
            cw, chh = max(1, round((box[2] - box[0]) * s)), max(1, round((box[3] - box[1]) * s))
            self.items.append({'cam': j % len(cams), 'box': box, 's': s, 'size': (cw, chh), 'pts': pts, 'hw': (h, w)})
        if mode == 'full':
            self.n_img, self.shape = k, (FH, FW)
            for j, it in enumerate(self.items): it['place'] = (j, 0, 0)
        else:
            place, n = shelf_pack([it['size'] for it in self.items])
            for it, p in zip(self.items, place): it['place'] = p
            self.n_img, self.shape = n, (CH, CW)
        self.pixels = self.n_img * self.shape[0] * self.shape[1]
        self.by_img = {}
        for j, it in enumerate(self.items): self.by_img.setdefault(it['place'][0], []).append(j)
        # crop rectangles as arrays, for the vectorised mapping back (canvas, x, y, w, h, scale, box x, box y)
        self.rect = np.array([(it['place'][0], it['place'][1], it['place'][2], it['size'][0], it['size'][1],
                               it['s'], it['box'][0], it['box'][1]) for it in self.items], np.float64)

    def frame_hw_of(self, j):
        return self.items[j]['hw']

    def build(self, frames, device, out=None):
        """frames: list of K entries, each an H x W x C uint8 tensor (C = 3 or 4, RGB(A), any strides) or None
        (camera missing from this batch). Returns float16 N x 3 x H x W in 0..1 (or float32 on mps/cpu)."""
        dt = torch.half if torch.device(device).type == 'cuda' else torch.float32
        if out is None: out = torch.empty((self.n_img, 3) + self.shape, device=device, dtype=dt)
        out.fill_(114 / 255)
        for f, it in zip(frames, self.items):
            if f is None: continue
            x1, y1, x2, y2 = it['box']; w, h = it['size']; ci, px, py = it['place']
            crop = f[y1:y2, x1:x2, :3].permute(2, 0, 1)[None].to(dt)
            out[ci, :, py:py + h, px:px + w] = F.interpolate(crop, size=(h, w), mode='bilinear', align_corners=False)[0] / 255
        return out

    def to_cameras_arrays(self, det):
        """Vectorised mapping back. det rows (x1, y1, x2, y2, score, cls, img) in canvas pixels ->
        (camera index, boxes in that camera's frame pixels (n x 4), class, score) as NumPy arrays, in det order.
        A box belongs to the first crop (lowest camera index) holding its centre; boxes in no crop are dropped."""
        d = (det.numpy() if isinstance(det, torch.Tensor) else np.asarray(det)).astype(np.float64).reshape(-1, 7)
        if len(d) == 0:
            return np.zeros(0, np.int64), np.zeros((0, 4)), np.zeros(0, np.int64), np.zeros(0)
        cx, cy, img = (d[:, 0] + d[:, 2]) / 2, (d[:, 1] + d[:, 3]) / 2, d[:, 6]
        R = self.rect
        hit = ((img[:, None] == R[:, 0]) & (cx[:, None] >= R[:, 1]) & (cx[:, None] < R[:, 1] + R[:, 3])
               & (cy[:, None] >= R[:, 2]) & (cy[:, None] < R[:, 2] + R[:, 4]))
        ok = hit.any(1); j = hit.argmax(1)[ok]; d = d[ok]; r = R[j]
        off = np.stack([r[:, 1], r[:, 2], r[:, 1], r[:, 2]], 1); org = np.stack([r[:, 6], r[:, 7], r[:, 6], r[:, 7]], 1)
        boxes = (d[:, :4] - off) / r[:, 5:6] + org
        return j, boxes, d[:, 5].astype(np.int64), d[:, 4]

    def feet_in_zone(self, j, boxes):
        """True where the bottom centre of each box (camera j[i]) lies inside that camera's zone polygon."""
        keep = np.zeros(len(j), bool)
        if len(j) == 0: return keep
        fx, fy = (boxes[:, 0] + boxes[:, 2]) / 2, boxes[:, 3]
        for cam in np.unique(j):
            sel = np.nonzero(j == cam)[0]; pts = self.items[cam]['pts']
            x, y, inside = fx[sel], fy[sel], np.zeros(len(sel), bool)
            for (ax, ay), (bx, by) in zip(pts, np.roll(pts, -1, 0)):      # even-odd ray casting
                cross = (ay > y) != (by > y)
                xi = ax + (y - ay) * (bx - ax) / np.where(by - ay == 0, 1e-12, by - ay)
                inside ^= cross & (x < xi)
            keep[sel] = inside
        return keep

    def to_cameras(self, det):
        """det rows (x1, y1, x2, y2, score, cls, img) in canvas pixels -> per camera [(x1, y1, x2, y2, cls, score)]
        in that camera's frame pixels. A box belongs to the crop holding its centre."""
        per = [[] for _ in range(self.k)]
        j, b, c, s = self.to_cameras_arrays(det)
        for jj, bb, cc, ss in zip(j.tolist(), b.tolist(), c.tolist(), s.tolist()):
            per[jj].append((bb[0], bb[1], bb[2], bb[3], cc, ss))
        return per


def fast_nms(p, conf=0.25, iou=0.7, keep=KEEP_CLASSES):
    """Raw YOLO11 output B x (4 + classes) x anchors -> rows (x1, y1, x2, y2, score, cls, img) on the CPU."""
    p = p[0] if isinstance(p, (list, tuple)) else p
    p = p.float().transpose(1, 2); sc, cl = p[..., 4:].max(-1)
    bi = (sc > conf).nonzero(as_tuple=False)
    if bi.shape[0] == 0: return torch.zeros(0, 7)
    b, n = bi[:, 0], bi[:, 1]; c = cl[b, n]
    k = torch.isin(c, torch.tensor(keep, device=c.device)); b, n, c = b[k], n[k], c[k]
    box = p[b, n, :4]; sv = sc[b, n]
    xy = torch.cat([box[:, :2] - box[:, 2:] / 2, box[:, :2] + box[:, 2:] / 2], 1)
    if xy.device.type == 'mps': xy, sv, b, c = xy.cpu(), sv.cpu(), b.cpu(), c.cpu()   # batched_nms is not on mps
    kk = torchvision.ops.batched_nms(xy, sv, b * 1000 + c, iou)
    return torch.cat([xy[kk], sv[kk, None], c[kk, None].float(), b[kk, None].float()], 1).cpu()


def detect(fwd, x, batch):
    """Run the detector over x in fixed batches of `batch` (padding the last one, as static TensorRT engines need)."""
    outs = []
    for i in range(0, x.shape[0], batch):
        xb = x[i:i + batch]; n = xb.shape[0]
        if n < batch: xb = torch.cat([xb, xb.new_zeros((batch - n,) + xb.shape[1:])])
        d = fast_nms(fwd(xb))
        d = d[d[:, 6] < n] if len(d) else d
        if len(d): d[:, 6] += i
        outs.append(d)
    return torch.cat(outs) if outs else torch.zeros(0, 7)
