"""One live DeepStream run: K cameras, real time, packed zone detection on TensorRT, then the tracker.

  nvurisrcbin x K (NVDEC, file looped, 25 fps, every 5th frame kept = 5 fps)
    -> nvstreammux (batch K) -> nvvideoconvert (RGBA, GPU memory) -> queue
    -> [probe: zone crops packed into canvases on the GPU, TensorRT, NMS, boxes mapped back, object meta added]
    -> nvtracker (NvSORT by default) -> fakesink (sync: paced like live cameras)

Everything per frame stays in C/CUDA (decode, batching, conversion, tracking). Python runs once per batch of K
frames, not once per camera, which is what limited the L4 test (one thread per camera plus one detect loop).

Usage (inside the container):  python3 ds_pack.py --cameras 60 --mode pack_sized --stream sub --out results/x.json
"""
import argparse, ctypes, json, os, statistics, sys, threading, time
from pathlib import Path

import gi
gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst
import pyds
import psutil
import torch

from pack_core import Plan, detect
from trt_engine import Engine, build

HERE = Path(__file__).resolve().parent
DS = Path('/opt/nvidia/deepstream/deepstream')
UNTRACKED = 0xFFFFFFFFFFFFFFFF
TRACKERS = {'nvsort': 'config_tracker_NvSORT.yml', 'iou': 'config_tracker_IOU.yml', 'nvdcf': 'config_tracker_NvDCF_perf.yml'}
STREAMS = {'main': (1280, 720), 'sub': (640, 360)}

ap = argparse.ArgumentParser()
ap.add_argument('--cameras', type=int, required=True)
ap.add_argument('--mode', default='pack_sized', choices=['pipeline_only', 'full', 'pack_same', 'pack_sized'])
ap.add_argument('--stream', default='sub', choices=list(STREAMS))
ap.add_argument('--tracker', default='nvsort', choices=list(TRACKERS) + ['none'])
ap.add_argument('--fps', type=int, default=5, help='analysed frames a second per camera (source is 25)')
ap.add_argument('--warmup', type=float, default=15)
ap.add_argument('--seconds', type=float, default=45)
ap.add_argument('--batch', type=int, default=16, help='TensorRT engine batch')
ap.add_argument('--media', default=str(HERE / 'media'))
ap.add_argument('--out', required=True)
A = ap.parse_args()

W, H = STREAMS[A.stream]
CAMS = json.loads((HERE / 'data' / 'cams.json').read_text())
K = A.cameras
MEM = int(getattr(pyds, 'NVBUF_MEM_CUDA_DEVICE', 2))      # NvBufSurfaceMemType: 2 = CUDA device memory

# ------------------------------------------------------------------ detector
PLAN = FWD = None
if A.mode != 'pipeline_only':
    PLAN = Plan(K, A.mode, CAMS, [(H, W)] * len(CAMS), ref_w=1280)
    eh, ew = PLAN.shape
    FWD = Engine(build(HERE / 'data' / 'yolo11s.pt', eh, ew, A.batch, HERE / 'engines'))
    CANVAS = torch.empty((PLAN.n_img, 3, eh, ew), device='cuda', dtype=torch.half)
    for _ in range(3): detect(FWD, CANVAS, A.batch)      # warm the engine
    torch.cuda.synchronize()

# ------------------------------------------------------------------ stats
ST = {'probe_s': [], 'fill': [], 'objects': 0, 'frames_in': 0, 'tracked': 0, 'seen': 0}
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


def frames_of(buf, bm):
    out, metas = [None] * K, [None] * K
    l = bm.frame_meta_list
    while l is not None:
        fm = pyds.NvDsFrameMeta.cast(l.data)
        j = fm.pad_index
        if j < K:
            _dt, shape, strides, cap, _size = pyds.get_nvds_buf_surface_gpu(hash(buf), fm.batch_id)
            ptr = ctypes.pythonapi.PyCapsule_GetPointer(cap, None)
            out[j] = torch.as_tensor(_Cai(ptr, shape, strides), device='cuda'); metas[j] = fm
        l = l.next
    return out, metas


def add_objects(bm, fm, boxes):
    for x1, y1, x2, y2, cls, sc in boxes:
        x1, y1 = max(0.0, x1), max(0.0, y1); x2, y2 = min(float(W - 1), x2), min(float(H - 1), y2)
        if x2 - x1 < 2 or y2 - y1 < 2: continue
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
    frames, metas = frames_of(buf, bm)
    x = PLAN.build(frames, 'cuda', out=CANVAS)
    per = PLAN.to_cameras(detect(FWD, x, A.batch))         # detect() ends with .cpu(): the GPU work is finished here
    n = 0
    for j, fm in enumerate(metas):
        if fm is not None and per[j]: add_objects(bm, fm, per[j]); n += len(per[j])
    if MEASURE['on']:
        with LOCK:
            ST['probe_s'].append(time.perf_counter() - t0); ST['fill'].append(sum(f is not None for f in frames))
            ST['objects'] += n; ST['frames_in'] += sum(f is not None for f in frames)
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


def make(kind, name, **props):
    e = Gst.ElementFactory.make(kind, name)
    if e is None: sys.exit(f'cannot create {kind}: is DeepStream installed and the GPU visible?')
    for k, v in props.items(): e.set_property(k.replace('_', '-'), v)
    return e


def main():
    Gst.init(None)
    pipe = Gst.Pipeline.new('pack')
    mux = make('nvstreammux', 'mux', batch_size=K, width=W, height=H, batched_push_timeout=int(1e6 / A.fps / 2),
               nvbuf_memory_type=MEM, gpu_id=0)
    if mux.find_property('live-source'): mux.set_property('live-source', 1)
    pipe.add(mux)
    for j in range(K):
        clip = Path(A.media) / A.stream / CAMS[j % len(CAMS)]['clip']
        if not clip.exists(): sys.exit(f'missing {clip}: run prepare.sh first')
        src = make('nvurisrcbin', f'src{j}', uri=clip.as_uri(), file_loop=True, drop_frame_interval=25 // A.fps,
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
        cfg = tracker_config(A.tracker); print('tracker config:', cfg, flush=True)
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
    res = {'mode': A.mode, 'stream': A.stream, 'frame': f'{W}x{H}', 'cameras': K, 'tracker': A.tracker, 'fps_target': A.fps}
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
