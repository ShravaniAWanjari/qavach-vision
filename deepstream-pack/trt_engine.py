"""Build and run static-shape TensorRT engines for yolo11s, fed and read as torch CUDA tensors.

Static shapes only: on the L4 a dynamic-shape engine crashed with "illegal memory access".
Engines are built on the GPU that runs them (they are not portable) and cached in engines/.
"""
import json, os, shutil, time
from pathlib import Path

import torch
import tensorrt as trt

LOG = trt.Logger(trt.Logger.WARNING)
TORCH_DT = {trt.float32: torch.float32, trt.float16: torch.float16, trt.int32: torch.int32}


def build(pt, h, w, batch, out_dir):
    """yolo11s.pt -> ONNX (h x w, fixed batch) -> FP16 TensorRT engine. Returns the engine path."""
    out_dir = Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    eng = out_dir / f'yolo11s_{h}x{w}_b{batch}.engine'
    if eng.exists(): return eng
    onnx = out_dir / f'yolo11s_{h}x{w}_b{batch}.onnx'
    if not onnx.exists():
        from ultralytics import YOLO
        src = YOLO(str(pt)).export(format='onnx', imgsz=(h, w), batch=batch, dynamic=False, simplify=True, half=False)
        shutil.move(str(src), str(onnx))
    t = time.time()
    b = trt.Builder(LOG); net = b.create_network(0); parser = trt.OnnxParser(net, LOG)
    if not parser.parse(onnx.read_bytes()):
        raise RuntimeError('ONNX parse failed: ' + '; '.join(str(parser.get_error(i)) for i in range(parser.num_errors)))
    cfg = b.create_builder_config(); cfg.set_flag(trt.BuilderFlag.FP16)
    cfg.set_memory_pool_limit(trt.MemoryPoolType.WORKSPACE, 2 << 30)
    ser = b.build_serialized_network(net, cfg)
    if ser is None: raise RuntimeError('TensorRT build failed')
    eng.write_bytes(bytes(ser))
    print(f'built {eng.name} in {time.time() - t:.0f} s', flush=True)
    return eng


class Engine:
    """Callable: x (batch x 3 x h x w CUDA tensor) -> raw output tensor (batch x 84 x anchors)."""

    def __init__(self, path):
        self.eng = trt.Runtime(LOG).deserialize_cuda_engine(Path(path).read_bytes())
        self.ctx = self.eng.create_execution_context()
        names = [self.eng.get_tensor_name(i) for i in range(self.eng.num_io_tensors)]
        self.inp = next(n for n in names if self.eng.get_tensor_mode(n) == trt.TensorIOMode.INPUT)
        self.out = next(n for n in names if self.eng.get_tensor_mode(n) == trt.TensorIOMode.OUTPUT)
        self.in_shape = tuple(self.eng.get_tensor_shape(self.inp))
        self.in_dt = TORCH_DT[self.eng.get_tensor_dtype(self.inp)]
        self.y = torch.empty(tuple(self.eng.get_tensor_shape(self.out)), device='cuda',
                             dtype=TORCH_DT[self.eng.get_tensor_dtype(self.out)])
        self.batch = self.in_shape[0]

    def __call__(self, x):
        x = x.to(self.in_dt).contiguous()
        assert tuple(x.shape) == self.in_shape, (tuple(x.shape), self.in_shape)
        self.ctx.set_tensor_address(self.inp, x.data_ptr()); self.ctx.set_tensor_address(self.out, self.y.data_ptr())
        s = torch.cuda.current_stream()
        if not self.ctx.execute_async_v3(s.cuda_stream): raise RuntimeError('TensorRT execution failed')
        return self.y
