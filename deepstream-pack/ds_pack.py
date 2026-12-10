"""One live DeepStream run: K cameras, real time, packed zone detection on TensorRT, then the tracker.

  nvurisrcbin x K (NVDEC, file looped, 25 fps, every 5th frame kept = 5 fps)
    -> nvstreammux (batch K) -> nvvideoconvert (RGBA, GPU memory) -> queue
    -> [probe: zone crops packed into canvases on the GPU, TensorRT, NMS, boxes mapped back, object meta added]
    -> nvtracker (NvSORT by default) -> fakesink (sync: paced like live cameras)

Fixes after the first RTX 4060 run (DeepStream-Packing-Research-Report.md, priority 1):
- detection runs on its own CUDA stream, not the legacy default stream that serialised it behind
  DeepStream's decoders, converter and tracker (and made TensorRT add extra synchronisations);
- every frame the probe has looked at is marked bInferDone = 1, otherwise nvtracker treats it as a skipped
  frame and drops all detections (tracked_share was None in every tracked run);
- the tracker config is the DeepStream sample with its track timings set for 5 analysed frames a second;
- looped files play at their real 25 fps (nvstreammux live-source=0, the sink syncs on the file timestamps)
  instead of as fast as NVDEC can decode; --pacing unpaced restores the old behaviour;
- nvstreammux waits one full frame interval (200 ms at 5 fps) for a batch instead of half, so a slow
  probe no longer turns into partial batches.

Priority 2 and 3:
- the zone crops of all cameras are packed by ONE kernel launch (fused_pack.py, Triton) instead of 3-4 small
  PyTorch kernels per camera; checked against the PyTorch packing at start-up, which is used if the check fails;
- boxes are mapped back to cameras with arrays instead of a Python loop, and only boxes whose feet are inside a
  camera's zone are attached for the tracker (--attach all restores every box), so far fewer pyds calls per batch;
- --stream mixed: most cameras on the substream, the cameras whose zones are smallest on the main stream at twice
  the scale (more detail where people are smallest), in one pipeline and one TensorRT engine;
- --src-fps 15: clips made at 15 fps (prepare.sh), every 3rd frame kept, for cameras set to send 15 fps.

Everything per frame stays in C/CUDA (decode, batching, conversion, tracking). Python runs once per batch of K
frames, not once per camera, which is what limited the L4 test (one thread per camera plus one detect loop).

Usage (inside the container):  python3 ds_pack.py --cameras 60 --mode pack_sized --stream sub --out results/x.json
"""
import argparse, ctypes, json, os, re, statistics, sys, threading, time
from pathlib import Path

import gi
gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst
import pyds
import numpy as np
import psutil
import torch

from pack_core import Plan, detect
import fused_pack
from trt_engine import Engine, build

HERE = Path(__file__).resolve().parent
DS = Path('/opt/nvidia/deepstream/deepstream')
UNTRACKED = 0xFFFFFFFFFFFFFFFF
TRACKERS = {'nvsort': 'config_tracker_NvSORT.yml', 'iou': 'config_tracker_IOU.yml', 'nvdcf': 'config_tracker_NvDCF_perf.yml'}
STREAMS = {'main': (1280, 720), 'sub': (640, 360)}

ap = argparse.ArgumentParser()
ap.add_argument('--cameras', type=int, required=True)
ap.add_argument('--mode', default='pack_sized', choices=['pipeline_only', 'full', 'pack_same', 'pack_sized'])
ap.add_argument('--stream', default='sub', choices=list(STREAMS) + ['mixed'])
ap.add_argument('--src-fps', type=int, default=25, choices=[25, 15], help='frame rate the cameras send (clips from prepare.sh)')
ap.add_argument('--main-ids', default='auto', help="mixed: camera ids on the main stream, or 'auto' (smallest zones)")
ap.add_argument('--main-share', type=float, default=0.27, help='mixed, auto: share of the demo cameras on the main stream')
ap.add_argument('--pack', default='fused', choices=['fused', 'torch'], help='one-kernel packing, or the PyTorch per-camera way')
ap.add_argument('--attach', default='zone', choices=['zone', 'all'], help='boxes given to the tracker: feet in the zone, or all')
ap.add_argument('--tracker', default='nvsort', choices=list(TRACKERS) + ['none'])
ap.add_argument('--fps', type=int, default=5, help='analysed frames a second per camera (source is 25)')
ap.add_argument('--warmup', type=float, default=15)
ap.add_argument('--seconds', type=float, default=45)
ap.add_argument('--batch', type=int, default=16, help='TensorRT engine batch')
ap.add_argument('--media', default=str(HERE / 'media'))
ap.add_argument('--pacing', default='realtime', choices=['realtime', 'unpaced'],
                help='realtime: looped files play at 25 fps like cameras; unpaced: as fast as NVDEC decodes (first run)')
ap.add_argument('--push-timeout-ms', type=float, default=None, help='nvstreammux batch wait (default one frame interval)')
ap.add_argument('--probation', type=int, default=2, help='tracker: frames before a new track gets an id (sample: 5 at 30 fps)')
ap.add_argument('--shadow', type=int, default=10, help='tracker: frames a lost track is kept (10 = 2 s at 5 fps)')
ap.add_argument('--out', required=True)
A = ap.parse_args()

W, H = STREAMS['main' if A.stream == 'mixed' else A.stream]
CAMS = json.loads((HERE / 'data' / 'cams.json').read_text())
K = A.cameras
assert A.src_fps % A.fps == 0, f'--src-fps {A.src_fps} is not a multiple of --fps {A.fps}'


def zone_area(c):
    z = c['zone']; return abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(z, z[1:] + z[:1]))) / 2


if A.stream == 'mixed':
    if A.main_ids == 'auto':
        n_main = max(1, round(A.main_share * len(CAMS)))
        MAIN_IDS = {c['id'] for c in sorted(CAMS, key=zone_area)[:n_main]}
    else:
        MAIN_IDS = set(A.main_ids.split(','))
    # nvstreammux scales every source to its own size (1280 x 720 here), so substream cameras arrive upscaled;
    # they keep the substream's detail, and decoding them costs a quarter of a main stream.
    CAMS_RUN = [dict(c, scale_sized_mac=min(1.0, 2 * c['scale_sized_mac'])) if c['id'] in MAIN_IDS else c for c in CAMS]
else:
    MAIN_IDS = {c['id'] for c in CAMS} if A.stream == 'main' else set()
    CAMS_RUN = CAMS


def source_of(c):
    folder = ('main' if c['id'] in MAIN_IDS else 'sub') + ('' if A.src_fps == 25 else f'_{A.src_fps}fps')
    return Path(A.media) / folder / c['clip']
MEM = int(getattr(pyds, 'NVBUF_MEM_CUDA_DEVICE', 2))      # NvBufSurfaceMemType: 2 = CUDA device memory
PUSH_US = int(1000 * (A.push_timeout_ms if A.push_timeout_ms is not None else 1000 / A.fps))
# Detection gets its own (non-blocking) CUDA stream. Torch work inside `with torch.cuda.stream(STREAM)` and the TensorRT
# call (Engine uses torch.cuda.current_stream()) then never wait on, or make others wait on, the legacy default stream.
# DeepStream elements finish their GPU work before they push a buffer, so the surfaces are ready when the probe runs.
STREAM = torch.cuda.Stream()

# ------------------------------------------------------------------ detector
PLAN = FWD = None
if A.mode != 'pipeline_only':
    PLAN = Plan(K, A.mode, CAMS_RUN, [(H, W)] * len(CAMS), ref_w=1280)
    eh, ew = PLAN.shape
    FWD = Engine(build(HERE / 'data' / 'yolo11s.pt', eh, ew, A.batch, HERE / 'engines'))
    PACKER, PACK_INFO = None, {'pack': 'torch'}
    if A.pack == 'fused':
        try:
            with torch.cuda.stream(STREAM):
                PACKER, diff = fused_pack.self_check(PLAN)
            PACK_INFO = {'pack': 'fused', 'pack_check_max_diff': round(diff, 6)}
            if diff > 2 / 255:
                PACKER = None; PACK_INFO = {'pack': 'torch', 'pack_fallback': f'fused check differed by {diff:.4f}'}
        except Exception as e:
            PACKER = None; PACK_INFO = {'pack': 'torch', 'pack_fallback': repr(e)[:300]}
    print('packing:', PACK_INFO, flush=True)
    with torch.cuda.stream(STREAM):
        CANVAS = fused_pack.fill_canvas(torch.empty((PLAN.n_img, 3, eh, ew), device='cuda', dtype=torch.half))
        for _ in range(3): detect(FWD, CANVAS, A.batch)  # warm the engine
    STREAM.synchronize()

# ------------------------------------------------------------------ stats
ST = {'probe_s': [], 'fill': [], 'objects': 0, 'detections': 0, 'frames_in': 0, 'tracked': 0, 'seen': 0}
SINK_FRAMES = [0] * K
LOCK = threading.Lock()
MEASURE = {'on': False}


class _Cai:
    """Wraps a DeepStream GPU surface (pitched RGBA) as a CUDA array so torch can read it without a copy."""
    def __init__(self, ptr, shape, strides):
        self.__cuda_array_interface__ = {'shape': tuple(shape), 'typestr': '|u1', 'data': (ptr, False),
                                         'strides': tuple(strides), 'version': 3}


ctypes.pythonapi.PyCapsule_GetPointer.restype = ctypes.c_void_p
ctypes.pythonapi.PyCapsule_GetPointer.argtypes = [ctypes.py_object, ctypes.c_char_p]


def frames_of(buf, bm, tensors):
    """Per camera: the frame's (address, row stride, pixel stride) for the fused packer, or a torch view of it
    (tensors=True) for the PyTorch packing; and the frame meta. None where a camera is missing from the batch."""
    out, metas = [None] * K, [None] * K
    l = bm.frame_meta_list
    while l is not None:
        fm = pyds.NvDsFrameMeta.cast(l.data)
        j = fm.pad_index
        if j < K:
            _dt, shape, strides, cap, _size = pyds.get_nvds_buf_surface_gpu(hash(buf), fm.batch_id)
            ptr = ctypes.pythonapi.PyCapsule_GetPointer(cap, None)
            out[j] = torch.as_tensor(_Cai(ptr, shape, strides), device='cuda') if tensors else (ptr, strides[0], strides[1])
            metas[j] = fm
        l = l.next
    return out, metas


def add_object(bm, fm, x1, y1, x2, y2, cls, sc):
    o = pyds.nvds_acquire_obj_meta_from_pool(bm)
    o.unique_component_id = 1; o.class_id = int(cls); o.confidence = float(sc); o.object_id = UNTRACKED
    r = o.rect_params; r.left, r.top, r.width, r.height = x1, y1, x2 - x1, y2 - y1
    d = o.detector_bbox_info.org_bbox_coords; d.left, d.top, d.width, d.height = x1, y1, x2 - x1, y2 - y1
    pyds.nvds_add_obj_meta_to_frame(fm, o, None)


def detect_probe(pad, info):
    buf = info.get_buffer()
    if buf is None or PLAN is None: return Gst.PadProbeReturn.OK
    t0 = time.perf_counter()
    bm = pyds.gst_buffer_get_nvds_batch_meta(hash(buf))
    frames, metas = frames_of(buf, bm, tensors=PACKER is None)
    with torch.cuda.stream(STREAM):
        x = PLAN.build(frames, 'cuda', out=CANVAS) if PACKER is None else PACKER(frames, CANVAS)
        det = detect(FWD, x, A.batch)                      # ends with .cpu(): waits for this stream only
    j, b, cls, sc = PLAN.to_cameras_arrays(det)
    found = len(j)
    if A.attach == 'zone' and found:
        keep = PLAN.feet_in_zone(j, b); j, b, cls, sc = j[keep], b[keep], cls[keep], sc[keep]
    if len(j):
        b[:, 0:2] = np.maximum(b[:, 0:2], 0.0); b[:, 2] = np.minimum(b[:, 2], W - 1.0); b[:, 3] = np.minimum(b[:, 3], H - 1.0)
        ok = ((b[:, 2] - b[:, 0]) >= 2) & ((b[:, 3] - b[:, 1]) >= 2); j, b, cls, sc = j[ok], b[ok], cls[ok], sc[ok]
    for fm in metas:
        if fm is not None: fm.bInferDone = 1               # what nvinfer would set: the tracker uses these boxes
    n = 0
    for jj, (x1, y1, x2, y2), cc, ss in zip(j.tolist(), b.tolist(), cls.tolist(), sc.tolist()):
        fm = metas[jj]
        if fm is not None: add_object(bm, fm, x1, y1, x2, y2, cc, ss); n += 1
    if MEASURE['on']:
        with LOCK:
            ST['probe_s'].append(time.perf_counter() - t0); ST['fill'].append(sum(f is not None for f in frames))
            ST['objects'] += n; ST['detections'] += found; ST['frames_in'] += sum(f is not None for f in frames)
    return Gst.PadProbeReturn.OK


def sink_probe(pad, info):
    buf = info.get_buffer()
    if buf is None or not MEASURE['on']: return Gst.PadProbeReturn.OK
    bm = pyds.gst_buffer_get_nvds_batch_meta(hash(buf))
    l = bm.frame_meta_list; sample = len(ST['probe_s']) % 25 == 0
    with LOCK:
        while l is not None:
            fm = pyds.NvDsFrameMeta.cast(l.data)
            if fm.pad_index < K: SINK_FRAMES[fm.pad_index] += 1
            if sample:                                     # check now and then that the tracker gives ids
                lo = fm.obj_meta_list
                while lo is not None:
                    o = pyds.NvDsObjectMeta.cast(lo.data); ST['seen'] += 1; ST['tracked'] += o.object_id != UNTRACKED
                    lo = lo.next
            l = l.next
    return Gst.PadProbeReturn.OK


# ------------------------------------------------------------------ pipeline
def tracker_config(name):
    """The sample tracker configs differ between DeepStream releases: use the asked one, else the closest that exists."""
    order = [TRACKERS[name]] + [v for v in ('config_tracker_NvSORT.yml', 'config_tracker_IOU.yml', 'config_tracker_NvDCF_perf.yml')
                                if v != TRACKERS[name]]
    for f in order:
        hits = sorted(DS.glob(f'samples/configs/**/{f}'))
        if hits: return hits[0]
    sys.exit(f'no tracker config found under {DS}/samples/configs; run with --tracker none')


def tracker_5fps(cfg):
    """Copy of the sample tracker config with its frame counts set for A.fps analysed frames a second. The samples are
    tuned for 30 fps: probationAge 5 would hold every new track back for a full second at 5 fps."""
    text = Path(cfg).read_text(); changed = {}
    for key, val in (('probationAge', A.probation), ('maxShadowTrackingAge', A.shadow)):
        text, n = re.subn(rf'^(\s*{key}\s*:\s*)\d+', rf'\g<1>{val}', text, flags=re.M)
        if n: changed[key] = val
    out = HERE / 'engines' / f'{Path(cfg).stem}_{A.fps}fps.yml'
    out.parent.mkdir(parents=True, exist_ok=True); out.write_text(text)
    return out, changed


def make(kind, name, **props):
    e = Gst.ElementFactory.make(kind, name)
    if e is None: sys.exit(f'cannot create {kind}: is DeepStream installed and the GPU visible?')
    for k, v in props.items(): e.set_property(k.replace('_', '-'), v)
    return e


TRK = {}


def main():
    Gst.init(None)
    pipe = Gst.Pipeline.new('pack')
    mux = make('nvstreammux', 'mux', batch_size=K, width=W, height=H, batched_push_timeout=PUSH_US,
               nvbuf_memory_type=MEM, gpu_id=0)
    # live-source=1 stamps batches with the wall clock, so the synced sink never slowed the looped files down and NVDEC
    # decoded flat out. With 0 the file timestamps are kept and the sink plays them at their real 25 fps.
    if mux.find_property('live-source'): mux.set_property('live-source', 1 if A.pacing == 'unpaced' else 0)
    pipe.add(mux)
    for j in range(K):
        clip = source_of(CAMS[j % len(CAMS)])
        if not clip.exists(): sys.exit(f'missing {clip}: run prepare.sh first')
        src = make('nvurisrcbin', f'src{j}', uri=clip.as_uri(), file_loop=True, drop_frame_interval=A.src_fps // A.fps,
                   cudadec_memtype=0, gpu_id=0)
        pipe.add(src)

        def on_pad(_src, pad, j=j):
            caps = pad.get_current_caps() or pad.query_caps(None)
            if not caps.get_structure(0).get_name().startswith('video'): return
            sp = mux.request_pad_simple(f'sink_{j}') if hasattr(mux, 'request_pad_simple') else mux.get_request_pad(f'sink_{j}')
            if pad.link(sp) != Gst.PadLinkReturn.OK: print(f'camera {j}: link failed', flush=True)
        src.connect('pad-added', on_pad)

    q1 = make('queue', 'q1')
    conv = make('nvvideoconvert', 'conv', nvbuf_memory_type=MEM, gpu_id=0)
    caps = make('capsfilter', 'caps', caps=Gst.Caps.from_string('video/x-raw(memory:NVMM), format=RGBA'))
    q2 = make('queue', 'q2')
    chain = [q1, conv, caps, q2]
    if A.tracker != 'none':
        cfg, TRK['changed'] = tracker_5fps(tracker_config(A.tracker)); TRK['config'] = str(cfg)
        print('tracker config:', cfg, TRK['changed'], flush=True)
        chain.append(make('nvtracker', 'tracker', ll_lib_file=str(DS / 'lib/libnvds_nvmultiobjecttracker.so'),
                          ll_config_file=str(cfg), tracker_width=640, tracker_height=384, gpu_id=0))
    sink = make('fakesink', 'sink', sync=True, qos=False)     # sync: frames are paced like live cameras
    chain.append(sink)
    for e in chain: pipe.add(e)
    mux.link(chain[0])
    for a, b in zip(chain, chain[1:]): a.link(b)
    q2.get_static_pad('src').add_probe(Gst.PadProbeType.BUFFER, detect_probe)
    sink.get_static_pad('sink').add_probe(Gst.PadProbeType.BUFFER, sink_probe)

    loop = GLib.MainLoop()
    bus = pipe.get_bus(); bus.add_signal_watch()
    err = {}

    def on_msg(_b, m):
        if m.type == Gst.MessageType.ERROR:
            e, dbg = m.parse_error(); err['msg'] = f'{e} | {dbg}'[:600]; loop.quit()
        elif m.type == Gst.MessageType.EOS: loop.quit()
    bus.connect('message', on_msg)

    gpu = sampler()
    proc = psutil.Process()
    res = {'mode': A.mode, 'stream': A.stream, 'frame': f'{W}x{H}', 'cameras': K, 'tracker': A.tracker, 'fps_target': A.fps,
           'pacing': A.pacing, 'push_timeout_ms': PUSH_US / 1000, 'detect_stream': 'own', 'src_fps': A.src_fps,
           'attach': A.attach, 'main_stream_cameras': sorted(MAIN_IDS) if A.stream == 'mixed' else None}
    if TRK: res.update(tracker_config=TRK['config'], tracker_overrides=TRK['changed'])
    if PLAN: res.update(**PACK_INFO)
    if PLAN: res.update(detector_images_per_batch=PLAN.n_img, image_shape=list(PLAN.shape),
                        pixels_per_camera_frame=round(PLAN.pixels / K))
    marks = {}

    def start():
        with LOCK:
            MEASURE['on'] = True; marks['t'] = time.perf_counter(); c = proc.cpu_times(); marks['cpu'] = c.user + c.system
        gpu['on'] = True
        GLib.timeout_add(int(A.seconds * 1000), stop)
        return False

    def stop():
        with LOCK:
            MEASURE['on'] = False; dt = time.perf_counter() - marks['t']; c = proc.cpu_times()
            cores = (c.user + c.system - marks['cpu']) / dt
            fps = [n / dt for n in SINK_FRAMES]; ps = ST['probe_s']
        gpu['on'] = False
        res.update(
            seconds=round(dt, 1), fps_per_camera_mean=round(statistics.mean(fps), 3), fps_per_camera_min=round(min(fps), 3),
            kept_up_pct=round(100 * statistics.mean(fps) / A.fps, 1),
            batches=len(ps), batch_fill_mean=round(statistics.mean(ST['fill']), 1) if ST['fill'] else None,
            probe_ms_p50=round(1000 * statistics.median(ps), 1) if ps else None,
            probe_ms_p95=round(1000 * sorted(ps)[int(0.95 * (len(ps) - 1))], 1) if ps else None,
            probe_busy_pct=round(100 * sum(ps) / dt, 1),
            objects_per_frame=round(ST['objects'] / max(1, ST['frames_in']), 2),
            detections_per_frame=round(ST['detections'] / max(1, ST['frames_in']), 2),
            tracked_share=round(ST['tracked'] / ST['seen'], 3) if ST['seen'] else None,
            cpu_cores=round(cores, 2), cpu_cores_per_camera=round(cores / K, 4), **gpu_summary(gpu))
        res['kept_up'] = res['kept_up_pct'] >= 97 and res['fps_per_camera_min'] >= 0.9 * A.fps
        loop.quit()
        return False

    GLib.timeout_add(int(A.warmup * 1000), start)
    if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE: err['msg'] = 'pipeline would not start'
    else: loop.run()
    if err: res['error'] = err['msg']; res['kept_up'] = False
    Path(A.out).parent.mkdir(parents=True, exist_ok=True)
    Path(A.out).write_text(json.dumps(res, indent=1))
    print(json.dumps(res), flush=True)
    os._exit(0)                                            # skip slow teardown of K decoders


def sampler():
    """GPU, video-decoder and memory use every 0.5 s while measuring (NVML; some values are missing under WSL)."""
    g = {'on': False, 'util': [], 'dec': [], 'mem': []}
    try:
        import pynvml; pynvml.nvmlInit(); h = pynvml.nvmlDeviceGetHandleByIndex(0)
    except Exception:
        return g

    def run():
        while True:
            if g['on']:
                for key, f in (('util', lambda: pynvml.nvmlDeviceGetUtilizationRates(h).gpu),
                               ('dec', lambda: pynvml.nvmlDeviceGetDecoderUtilization(h)[0]),
                               ('mem', lambda: pynvml.nvmlDeviceGetMemoryInfo(h).used / 2 ** 20)):
                    try: g[key].append(f())
                    except Exception: pass
            time.sleep(0.5)
    threading.Thread(target=run, daemon=True).start()
    return g


def gpu_summary(g):
    m = lambda v: round(statistics.mean(v), 1) if v else None
    return {'gpu_busy_pct': m(g['util']), 'nvdec_busy_pct': m(g['dec']), 'gpu_mem_mb_max': round(max(g['mem'])) if g['mem'] else None}


if __name__ == '__main__':
    main()
