"""Fixed 512-square LaMa graph. Only load the pinned model verified by runner."""

import onnx
import torch as t
import torch.nn.functional as F
from . import kernels


def make(model_bytes, gpu):
    t.set_num_threads(1)
    t.set_grad_enabled(False)
    t.cuda.set_device(gpu)
    dt = t.float16
    device = f"cuda:{gpu}"
    t.backends.cudnn.allow_tf32 = True
    H = Wd = 512
    h = ww = 64
    q = 33
    model = onnx.load_model_from_string(model_bytes).graph
    vals = {
        w.name: t.from_numpy(onnx.numpy_helper.to_array(w).copy()).to(
            device=device, dtype=(t.float32 if len(w.dims) < 4 else dt)
        )
        for w in model.initializer
    }
    for n in model.node:
        if n.op_type in ["Conv", "ConvTranspose"]:
            for key in n.input[1:]:
                vals[key] = vals[key].to(dt)
    W = {
        n.name.replace("/generator/model/model.", "").rsplit("/", 1)[0]: tuple(
            vals[key] for key in n.input[1:]
        )
        for n in model.node
        if n.op_type in ["Conv", "ConvTranspose", "BatchNormalization"]
    }
    # Scale residual convolutions to fit FP16. Mean scales by 1/8, variance and epsilon by 1/64.
    for p, v in list(W.items()):
        if p.endswith(
            ("/ffc/convl2l", "/ffc/convg2l", "/ffc/convl2g", "/ffc/convg2g/conv2")
        ) and p.split("/")[0] not in ("1", "2", "3", "4"):
            W[p] = tuple(w / 8 for w in v)
        if p.endswith(("/bn_l", "/bn_g")):
            w, b, m, v = v
            W[p] = (w, b, m / 8, v / 64)
    W = {
        k: tuple(
            w.contiguous(memory_format=t.channels_last) if w.ndim == 4 else w for w in v
        )
        for k, v in W.items()
    }

    def conv(x, p, s=1, pad=0):
        return F.conv2d(kernels.pad(x, pad) if pad else x, *W[p], stride=s)

    B = {
        k: (
            wt * t.rsqrt(var + (1e-5 / 64 if k.endswith(("/bn_l", "/bn_g")) else 1e-5)),
            b,
            m,
        )
        for k, (wt, b, m, var) in [(k, v) for k, v in W.items() if len(v) == 4]
    }

    def bn(x, p, z=None, r=None):
        return kernels.bn(x, *B[p], z, r)

    A = t.zeros((H, Wd, 3), dtype=t.uint8, device=device)
    M = t.zeros((H, Wd), dtype=t.uint8, device=device)

    def run():
        image = A.permute(2, 0, 1).flip(0).unsqueeze(0).float() * (1 / 255)
        mask = M[None, None].float()
        x = (
            t.cat((image * (1 - mask), mask), 1)
            .to(dt)
            .contiguous(memory_format=t.channels_last)
        )
        x = conv(x, "1/ffc/convl2l", 1, 3).relu_()
        for j in [2, 3]:
            x = conv(x, f"{j}/ffc/convl2l", 2, 1).relu_()
        l = conv(x, "4/ffc/convl2l", 2, 1).relu_()
        g = conv(x, "4/ffc/convl2g", 2, 1).relu_()
        for j in range(5, 23):
            L, G = l, g
            for k in [1, 2]:
                a = f"{j}/conv{k}/"
                b = a + "ffc/"
                u = b + "convg2g/"
                ll = conv(l, b + "convl2l", 1, 1), conv(g, b + "convg2l", 1, 1)
                z = conv(g, u + "conv1/conv1.0").relu_()
                ft = t.view_as_real(t.fft.rfft2(z.float().contiguous(), norm="ortho"))
                ft = ft.permute(0, 2, 3, 1, 4).reshape(1, h, q, -1).permute(0, 3, 1, 2)
                ft = conv(ft.to(z.dtype), u + "fu/conv_layer").relu_()
                fft = (
                    t.view_as_complex(
                        ft.float().permute(0, 2, 3, 1).contiguous().view(1, h, q, -1, 2)
                    )
                    .permute(0, 3, 1, 2)
                    .contiguous()
                )
                y = t.fft.irfft2(fft, s=(h, ww), norm="ortho").to(z.dtype)
                gg = conv(l, b + "convl2g", 1, 1), conv(z + y, u + "conv2")
                l = bn(ll[0], a + "bn_l", ll[1], L if k == 2 else None)
                g = bn(gg[0], a + "bn_g", gg[1], G if k == 2 else None)

        x = t.cat((l, g), 1)
        for j in [24, 27, 30]:
            x = bn(
                F.conv_transpose2d(
                    x, *W[str(j)], stride=2, padding=1, output_padding=1
                ),
                str(j + 1),
            )
        logits = conv(x, "34", 1, 3).float()
        x = ((logits.sigmoid() * mask + (1 - mask) * image) * 255).clip(0, 255)
        return (
            t.isfinite(logits).all(),
            x[0].flip(0).permute(1, 2, 0).to(t.uint8).contiguous(),
        )

    # Compile kernels and initialize FFT plans before capture on a side stream.
    s = t.cuda.Stream()
    s.wait_stream(t.cuda.current_stream())
    with t.cuda.stream(s):
        for _ in range(4):
            run()
    t.cuda.current_stream().wait_stream(s)
    cg = t.cuda.CUDAGraph()
    with t.cuda.graph(cg):
        valid, pixels = run()

    def infer(a, m):
        A.copy_(t.from_numpy(a))
        M.copy_(t.from_numpy(m))
        cg.replay()
        y = pixels.cpu().numpy()
        if not valid.item():
            raise FloatingPointError("nonfinite LaMa logits")
        return y

    # CUDA graph replay uses captured storage addresses. Keep all external
    # weights and normalization parameters alive for the lifetime of infer.
    infer.weights = (W, B)
    return infer
