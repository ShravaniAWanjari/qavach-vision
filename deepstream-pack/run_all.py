"""Runs the whole test and writes results/summary.json and results/SUMMARY.md.

1. prepare.sh: clips -> 25 fps main stream (1280x720) and substream (640x360)
2. bench_detector.py: detector-only ceiling on this GPU (also builds the TensorRT engines)
3. ds_pack.py at rising camera counts, per setup, until it falls behind real time
4. at the highest camera count that kept up (sub/pack_sized): one run each without the tracker, with the old
   PyTorch packing, and with every box attached, to price each of those
5. projection to the L4 using the L4's measured detector speed

Usage (inside the container):  python3 run_all.py            # about 40-60 minutes
                                python3 run_all.py --quick    # about 10 minutes, smoke test
"""
import argparse, json, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument('--quick', action='store_true')
ap.add_argument('--ladder', default='40,45,50,55,60,75,90,110,130,160,200')
ap.add_argument('--results', default='results', help='output folder (keep earlier runs by giving a new name)')
A = ap.parse_args()
RES = HERE / A.results; RES.mkdir(exist_ok=True)

LADDER = [10, 20] if A.quick else [int(v) for v in A.ladder.split(',')]
WARM, SECS = (8, 15) if A.quick else (15, 45)
# (stream, mode, frame rate the cameras send). 15 fps = cameras set to send less, every 3rd frame analysed.
SETUPS = [('sub', 'pipeline_only', 25), ('sub', 'pack_sized', 25), ('sub', 'full', 25), ('main', 'pipeline_only', 25),
          ('main', 'pack_sized', 25), ('main', 'pipeline_only', 15), ('sub', 'pack_sized', 15), ('main', 'pack_sized', 15), ('mixed', 'pack_sized', 25)]
if A.quick: SETUPS = [('sub', 'pipeline_only', 25), ('sub', 'pack_sized', 25), ('mixed', 'pack_sized', 25)]


def key_of(stream, mode, fps): return f'{stream}/{mode}' + ('' if fps == 25 else f'@{fps}fps')

# L4, measured 9-10 Dec 2026 (colab-pack-l4): TensorRT, ms of GPU per camera frame; NVDEC limit for the main stream
L4 = {('sub', 'pack_sized'): 0.775, ('main', 'pack_sized'): 0.779, ('main', 'full'): 0.834, ('sub', 'full'): 0.834}
L4_MAIN_NVDEC_CAMERAS = {25: 150, 15: 250}          # 15 fps: 40% less decoding
L4_MONTH, CORE_MONTH, BUSY = 584.0, 29.2, 0.8


def log(*a): print(time.strftime('%H:%M:%S'), *a, flush=True)


def sh(cmd, timeout=None):
    log('$', ' '.join(map(str, cmd)))
    return subprocess.run([str(c) for c in cmd], cwd=HERE, timeout=timeout)


def live(stream, mode, k, fps=25, tracker='nvsort', extra=(), tag=''):
    out = RES / f'live_{stream}_{mode}{"" if fps == 25 else f"_{fps}fps"}_{tracker}{tag}_{k}.json'
    try:
        sh([sys.executable, 'ds_pack.py', '--cameras', k, '--mode', mode, '--stream', stream, '--tracker', tracker,
            '--src-fps', fps, '--warmup', WARM, '--seconds', SECS, '--out', out, *extra], timeout=WARM + SECS + 240)
        return json.loads(out.read_text())
    except Exception as e:
        return {'stream': stream, 'mode': mode, 'cameras': k, 'tracker': tracker, 'kept_up': False, 'error': repr(e)[:300]}


def main():
    t0 = time.time()
    sh(['bash', 'prepare.sh'])
    gpu = subprocess.run(['nvidia-smi', '--query-gpu=name,driver_version,memory.total', '--format=csv,noheader'],
                         capture_output=True, text=True).stdout.strip()
    log('GPU:', gpu)
    summary = {'gpu': gpu, 'quick': A.quick, 'when': time.strftime('%Y-%m-%d %H:%M'), 'detector': {}, 'live': {}}

    for s in ('sub', 'main'):
        out = RES / f'detector_{s}.json'
        sh([sys.executable, 'bench_detector.py', '--stream', s, '--out', out] + (['--cameras', '11,110', '--seconds', '4'] if A.quick else []))
        summary['detector'][s] = json.loads(out.read_text())['rows']

    for stream, mode, fps in SETUPS:
        rows = []
        for k in LADDER:
            r = live(stream, mode, k, fps); rows.append(r)
            log('live', stream, mode, k, {x: r.get(x) for x in ('kept_up', 'kept_up_pct', 'fps_per_camera_min', 'probe_busy_pct',
                                                              'gpu_busy_pct', 'nvdec_busy_pct', 'cpu_cores', 'error')})
            if not r.get('kept_up'): break
        summary['live'][key_of(stream, mode, fps)] = rows
        (RES / 'summary.json').write_text(json.dumps(summary, indent=1))

    best = [r for r in summary['live'].get('sub/pack_sized', []) if r.get('kept_up')]
    if best:
        k = best[-1]['cameras']
        summary['tracker_off'] = {'with': best[-1], 'without': live('sub', 'pack_sized', k, tracker='none')}
        summary['ablations'] = {'with': best[-1],
                                'torch_packing': live('sub', 'pack_sized', k, extra=['--pack', 'torch'], tag='_torchpack'),
                                'attach_all': live('sub', 'pack_sized', k, extra=['--attach', 'all'], tag='_attachall')}

    summary['projection'] = project(summary)
    (RES / 'summary.json').write_text(json.dumps(summary, indent=1))
    (RES / 'SUMMARY.md').write_text(report(summary))
    log(f'done in {(time.time() - t0) / 60:.0f} min'); print((RES / 'SUMMARY.md').read_text())


def project(s):
    """Pipeline efficiency on this GPU (live cameras / detector-only ceiling) applied to the L4's detector speed."""
    out = []
    for key, rows in s['live'].items():
        stream, rest = key.split('/'); mode, _, f = rest.partition('@'); fps = int(f[:-3]) if f else 25
        if mode == 'pipeline_only': continue
        ok = [r for r in rows if r.get('kept_up')]
        live_max = ok[-1]['cameras'] if ok else 0
        fell = next((r for r in rows if not r.get('kept_up')), None)
        dstream = 'main' if stream == 'mixed' else stream      # mixed: main-stream sized frames (approximate)
        det = [r for r in s['detector'].get(dstream, []) if r['mode'] == mode and 'error' not in r]
        if not det: continue
        top = max(r['cameras_in_step'] for r in det)
        ceiling = max(r['cameras_at_5fps_100pct'] for r in det if r['cameras_in_step'] == top)
        dec = [r for r in s['live'].get(key_of(stream, 'pipeline_only', fps), [])]
        dec_ok = [r['cameras'] for r in dec if r.get('kept_up')]
        dec_limit = None if (not dec or dec[-1].get('kept_up')) else (max(dec_ok) if dec_ok else 0)
        eff = min(1.0, live_max / ceiling) if ceiling else 0
        r = {'setup': key, 'live_cameras_this_gpu': live_max, 'next_step_failed_at': fell['cameras'] if fell else None,
             'detector_ceiling_this_gpu': ceiling, 'decode_only_limit_this_gpu': dec_limit,
             'pipeline_efficiency': round(eff, 2), 'limited_by_decoding_here': bool(dec_limit and live_max >= dec_limit - 30),
             'cpu_cores_per_camera': ok[-1].get('cpu_cores_per_camera') if ok else None}
        if (dstream, mode) in L4:
            l4_cap = BUSY / (5 * L4[(dstream, mode)] / 1000)         # cameras at 80% busy, detector only
            l4 = l4_cap * eff
            if stream == 'main': l4 = min(l4, L4_MAIN_NVDEC_CAMERAS[fps])
            cpu = (r['cpu_cores_per_camera'] or 0) * CORE_MONTH
            r.update(l4_detector_only_cameras=round(l4_cap), l4_projected_cameras=round(l4),
                     l4_gpu_per_camera_month=round(L4_MONTH / l4, 2) if l4 else None, cpu_per_camera_month=round(cpu, 2),
                     l4_total_per_camera_month=round(L4_MONTH / l4 + cpu, 2) if l4 else None)
        out.append(r)
    return out


def report(s):
    L = [f"# DeepStream packing test\n\nGPU: {s['gpu']}  ({s['when']}{', quick run' if s['quick'] else ''})\n",
         '## Detector only on this GPU (TensorRT FP16, batch 16)\n',
         '| stream | mode | packing | cameras | ms per camera frame | cameras at 5 fps, 100% |', '|---|---|---|---|---|---|']
    for st, rows in s['detector'].items():
        for r in rows:
            if 'error' in r: L.append(f"| {st} | {r['mode']} | {r.get('pack_impl')} | {r['cameras_in_step']} | error: {r['error'][:60]} | |"); continue
            L.append(f"| {st} | {r['mode']} | {r.get('pack_impl', 'torch')} | {r['cameras_in_step']} | {r['ms_per_camera_frame']} | {r['cameras_at_5fps_100pct']} |")
    first = next((r for rows in s['live'].values() for r in rows if 'pacing' in r), {})
    L += ['\n## Live DeepStream runs (5 fps analysed per camera, NvSORT tracker)\n',
          f"Settings: pacing {first.get('pacing')}, batch wait {first.get('push_timeout_ms')} ms, packing {first.get('pack')}"
          f"{' (fell back: ' + first['pack_fallback'] + ')' if first.get('pack_fallback') else ''}, boxes attached: {first.get('attach')}, "
          f"tracker overrides {first.get('tracker_overrides')}.\n",
          '| setup | cameras | kept up | fps/camera (min) | probe busy % | GPU % | NVDEC % | CPU cores | GPU MB | error |', '|---|---|---|---|---|---|---|---|---|---|']
    for key, rows in s['live'].items():
        for r in rows:
            L.append(f"| {key} | {r.get('cameras')} | {r.get('kept_up')} | {r.get('fps_per_camera_mean')} ({r.get('fps_per_camera_min')}) | "
                     f"{r.get('probe_busy_pct')} | {r.get('gpu_busy_pct')} | {r.get('nvdec_busy_pct')} | {r.get('cpu_cores')} | "
                     f"{r.get('gpu_mem_mb_max')} | {(r.get('error') or '')[:80]} |")
    if s.get('tracker_off'):
        w, o = s['tracker_off']['with'], s['tracker_off']['without']
        L.append(f"\nTracker cost at {w.get('cameras')} cameras: CPU {w.get('cpu_cores')} cores with, {o.get('cpu_cores')} without; "
                 f"GPU {w.get('gpu_busy_pct')}% with, {o.get('gpu_busy_pct')}% without; tracked share {w.get('tracked_share')}.")
    if s.get('ablations'):
        a = s['ablations']; f = lambda r: (f"{r.get('fps_per_camera_mean')} fps/camera, probe p50 {r.get('probe_ms_p50')} ms, "
                                          f"busy {r.get('probe_busy_pct')}%, CPU {r.get('cpu_cores')} cores, kept up {r.get('kept_up')}")
        L += [f"\nAt {a['with'].get('cameras')} cameras (sub/pack_sized):",
              f"- as run: {f(a['with'])}; {a['with'].get('objects_per_frame')} boxes attached of {a['with'].get('detections_per_frame')} found per frame",
              f"- old PyTorch packing: {f(a['torch_packing'])}",
              f"- every box attached: {f(a['attach_all'])}"]
    L += ['\n## Projection to the L4\n', '```', json.dumps(s['projection'], indent=1), '```']
    return '\n'.join(L) + '\n'


if __name__ == '__main__':
    main()
