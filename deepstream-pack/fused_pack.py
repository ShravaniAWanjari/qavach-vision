"""Zone packing in ONE GPU kernel launch for all cameras (report priority 2).

Plan.build() packs camera by camera from Python: per camera a slice, a permute, a cast, F.interpolate and a divide,
so 3-4 kernel launches per camera (hundreds per batch at 100+ cameras) plus a full-canvas grey fill every batch.
FusedPacker does the same work in a single Triton kernel: a small table (frame address, row stride, pixel stride)
is copied up per batch, and every output pixel of every crop is computed in one launch, straight from the
DeepStream surface (RGBA, pitched rows) or any H x W x C uint8 CUDA tensor.

Bilinear sampling follows torch's F.interpolate(mode='bilinear', align_corners=False) exactly (same source index,
same clamping, same weights), so the canvases match Plan.build() to within FP16 rounding. `emulate()` is the same
arithmetic in NumPy, used on the Mac to check the index math against Plan.build() without a GPU.

Canvases must be filled grey once (fill_canvas); afterwards only crop pixels are written, and a missing camera's
crop is written grey, so gaps never change. If Triton is missing or the start-up check fails, callers fall back to
Plan.build() and record why.
"""
import numpy as np
import torch

GREY = 114 / 255
BLOCK = 1024

try:
    import triton
    import triton.language as tl
except Exception as e:                      # no Triton (Mac, or a torch build without it)
    triton = None
    TRITON_ERROR = repr(e)[:200]
else:
    TRITON_ERROR = None

    @triton.jit
    def _pack_kernel(tab, prm, out, CH: tl.constexpr, CW: tl.constexpr, BLOCK: tl.constexpr):
        j = tl.program_id(0)
        blk = tl.program_id(1)
        base = tl.load(tab + j * 3)          # frame address (0 = camera missing from this batch)
        row = tl.load(tab + j * 3 + 1)       # bytes per row (pitch)
        pix = tl.load(tab + j * 3 + 2)       # bytes per pixel (4 = RGBA, 3 = RGB)
        bx = tl.load(prm + j * 9 + 0)
        by = tl.load(prm + j * 9 + 1)
        bw = tl.load(prm + j * 9 + 2)
        bh = tl.load(prm + j * 9 + 3)
        ow = tl.load(prm + j * 9 + 4)
        oh = tl.load(prm + j * 9 + 5)
        ci = tl.load(prm + j * 9 + 6)
        px = tl.load(prm + j * 9 + 7)
        py = tl.load(prm + j * 9 + 8)

        offs = blk * BLOCK + tl.arange(0, BLOCK)
        m = offs < ow * oh
        ox = offs % ow
        oy = offs // ow
        # torch area_pixel_compute_source_index, align_corners=False, clamped at 0
        fx = tl.maximum((ox.to(tl.float32) + 0.5) * (bw.to(tl.float32) / ow.to(tl.float32)) - 0.5, 0.0)
        fy = tl.maximum((oy.to(tl.float32) + 0.5) * (bh.to(tl.float32) / oh.to(tl.float32)) - 0.5, 0.0)
        x0 = tl.minimum(fx.to(tl.int32), bw - 1)
        y0 = tl.minimum(fy.to(tl.int32), bh - 1)
        lx = fx - x0.to(tl.float32)
        ly = fy - y0.to(tl.float32)
        x1 = tl.where(x0 < bw - 1, x0 + 1, x0)
        y1 = tl.where(y0 < bh - 1, y0 + 1, y0)

        valid = base != 0
        lm = m & valid
        src = base.to(tl.pointer_type(tl.uint8))
        r0 = (by + y0).to(tl.int64) * row
        r1 = (by + y1).to(tl.int64) * row
        c0 = (bx + x0).to(tl.int64) * pix
        c1 = (bx + x1).to(tl.int64) * pix
        dst_row = (py + oy).to(tl.int64) * CW + px + ox
        for c in tl.static_range(3):
            p00 = tl.load(src + r0 + c0 + c, mask=lm, other=0).to(tl.float32)
            p01 = tl.load(src + r0 + c1 + c, mask=lm, other=0).to(tl.float32)
            p10 = tl.load(src + r1 + c0 + c, mask=lm, other=0).to(tl.float32)
            p11 = tl.load(src + r1 + c1 + c, mask=lm, other=0).to(tl.float32)
            v = (1.0 - ly) * ((1.0 - lx) * p00 + lx * p01) + ly * ((1.0 - lx) * p10 + lx * p11)
            v = tl.where(valid, v / 255.0, 114.0 / 255.0)
            plane = (ci * 3 + c).to(tl.int64) * (CH * CW)
            tl.store(out + plane + dst_row, v.to(tl.float16), mask=m)


def params(plan):
    """Per-crop constants (bx, by, bw, bh, ow, oh, canvas, px, py) as an int32 array, one row per camera."""
    rows = []
    for it in plan.items:
        x1, y1, x2, y2 = it['box']; w, h = it['size']; ci, px, py = it['place']
        rows.append((x1, y1, x2 - x1, y2 - y1, w, h, ci, px, py))
    return np.asarray(rows, np.int32)


def desc(t):
    """(address, row stride, pixel stride) of an H x W x C uint8 CUDA tensor (C >= 3, channels contiguous)."""
    assert t.dtype == torch.uint8 and t.stride(2) == 1, (t.dtype, t.stride())
    return (t.data_ptr(), t.stride(0), t.stride(1))


def fill_canvas(out):
    out.fill_(GREY)
    return out


class FusedPacker:
    """packer(descs, out): descs = K entries (address, row stride, pixel stride) or None. One kernel launch."""

    def __init__(self, plan, device='cuda'):
        if triton is None: raise RuntimeError(f'Triton not available: {TRITON_ERROR}')
        self.plan, self.k = plan, plan.k
        p = params(plan)
        self.prm = torch.from_numpy(p).to(device)
        self.blocks = int(-(-int((p[:, 4] * p[:, 5]).max()) // BLOCK))
        self.tab_h = torch.zeros((self.k, 3), dtype=torch.int64).pin_memory()
        self.tab_np = self.tab_h.numpy()
        self.tab = torch.zeros((self.k, 3), dtype=torch.int64, device=device)

    def __call__(self, descs, out):
        t = self.tab_np
        for j, d in enumerate(descs):
            if d is None: t[j] = 0
            else: t[j] = d
        self.tab.copy_(self.tab_h, non_blocking=True)     # ordered on the current stream before the kernel
        ch, cw = self.plan.shape
        _pack_kernel[(self.k, self.blocks)](self.tab, self.prm, out, CH=ch, CW=cw, BLOCK=BLOCK)
        return out


def emulate(plan, frames):
    """NumPy copy of the kernel's arithmetic (float32 like the kernel), on H x W x C uint8 arrays (None = missing).
    Returns N x 3 x CH x CW float32 canvases. For checking the index math against Plan.build() without a GPU."""
    ch, cw = plan.shape
    out = np.full((plan.n_img, 3, ch, cw), GREY, np.float32)
    for f, row in zip(frames, params(plan)):
        bx, by, bw, bh, ow, oh, ci, px, py = (int(v) for v in row)
        oy, ox = np.meshgrid(np.arange(oh, dtype=np.float32), np.arange(ow, dtype=np.float32), indexing='ij')
        if f is None: out[ci, :, py:py + oh, px:px + ow] = GREY; continue
        fx = np.maximum((ox + np.float32(0.5)) * np.float32(np.float32(bw) / np.float32(ow)) - np.float32(0.5), np.float32(0))
        fy = np.maximum((oy + np.float32(0.5)) * np.float32(np.float32(bh) / np.float32(oh)) - np.float32(0.5), np.float32(0))
        x0 = np.minimum(fx.astype(np.int32), bw - 1); y0 = np.minimum(fy.astype(np.int32), bh - 1)
        lx = fx - x0; ly = fy - y0
        x1 = np.where(x0 < bw - 1, x0 + 1, x0); y1 = np.where(y0 < bh - 1, y0 + 1, y0)
        for c in range(3):
            g = f[..., c].astype(np.float32)
            p00 = g[by + y0, bx + x0]; p01 = g[by + y0, bx + x1]; p10 = g[by + y1, bx + x0]; p11 = g[by + y1, bx + x1]
            v = (1 - ly) * ((1 - lx) * p00 + lx * p01) + ly * ((1 - lx) * p10 + lx * p11)
            out[ci, c, py:py + oh, px:px + ow] = v / np.float32(255)
    return out


def self_check(plan, device='cuda', pitch_align=512, rgba=True, seed=0):
    """Start-up check on the GPU: random frames laid out like DeepStream surfaces, one camera missing,
    FusedPacker vs Plan.build(). Returns (packer, max abs difference); raises if Triton can't run here."""
    g = torch.Generator(device='cpu').manual_seed(seed)
    frames, descs = [], []
    for j, it in enumerate(plan.items):
        h, w = plan.frame_hw_of(j)
        c = 4 if rgba else 3
        pitch = (w * c + pitch_align - 1) // pitch_align * pitch_align
        buf = torch.randint(0, 256, (h, pitch), generator=g, dtype=torch.uint8).to(device)
        v = buf[:, :w * c].view(h, w, c)
        missing = j == len(plan.items) // 2
        frames.append(None if missing else v); descs.append(None if missing else desc(v))
    ref = plan.build(frames, device)
    packer = FusedPacker(plan, device)
    out = fill_canvas(torch.empty_like(ref))
    packer(descs, out)
    torch.cuda.synchronize()
    return packer, float((out.float() - ref.float()).abs().max())
