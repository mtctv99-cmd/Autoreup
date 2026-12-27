"""Scaled FP16 LaMa with FP32 Fourier transforms, specific to the tested ONNX export."""

import torch as t
import torch.nn.functional as F
import onnx


def make(model_path, gpu):
    t.set_num_threads(1)
    t.set_grad_enabled(False)
    t.cuda.set_device(gpu)
    dt = t.float16
    device = "cuda:" + str(gpu)
    t.backends.cudnn.allow_tf32 = True
    model = onnx.load(model_path).graph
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
    # Scale FFC output by 1/8 to avoid FP16 overflow. Adjust batch norm means, variances and epsilon accordingly.
    for p, v in list(W.items()):
        if p.endswith(
            ("/ffc/convl2l", "/ffc/convg2l", "/ffc/convl2g", "/ffc/convg2g/conv2")
        ) and p.split("/")[0] not in ("1", "2", "3", "4"):
            W[p] = tuple(w / 8 for w in v)
        if p.endswith(("/bn_l", "/bn_g")):
            w, b, m, v = v
            W[p] = (w, b, m / 8, v / 64)

    def conv(x, p, s=1, pad=0):
        return F.conv2d(
            F.pad(x, (pad,) * 4, mode="reflect") if pad else x, *W[p], stride=s
        )

    def bn(x, p):
        w, b, mean, var = W[p]
        return F.batch_norm(
            x,
            mean,
            var,
            w,
            b,
            training=False,
            eps=(1.0e-5 / 64 if p.endswith(("/bn_l", "/bn_g")) else 1.0e-5),
        ).to(dt)

    A = t.zeros((512, 512, 3), dtype=t.uint8, device=device)
    M = t.zeros((512, 512), dtype=t.uint8, device=device)

    def run():
        image = A.permute(2, 0, 1).flip(0).unsqueeze(0).float() * (1 / 255)
        mask = M[None, None].float()
        x = (
            t.cat((image * (1 - mask), mask), 1)
            .to(dt)
            .contiguous(memory_format=t.contiguous_format)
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
                ll = conv(l, b + "convl2l", 1, 1) + conv(g, b + "convg2l", 1, 1)
                z = conv(g, u + "conv1/conv1.0").relu_()
                ft = t.view_as_real(t.fft.rfft2(z.float(), norm="ortho"))
                ft = ft.permute(0, 1, 4, 2, 3).reshape(1, -1, 64, 33)
                ft = conv(ft.to(z.dtype), u + "fu/conv_layer").relu_()
                fft = t.view_as_complex(
                    ft.float()
                    .reshape(1, -1, 2, 64, 33)
                    .permute(0, 1, 3, 4, 2)
                    .contiguous()
                )
                y = t.fft.irfft2(fft, s=(64, 64), norm="ortho").to(z.dtype)
                gg = conv(l, b + "convl2g", 1, 1) + conv(z + y, u + "conv2")
                l = bn(ll, a + "bn_l").relu_()
                g = bn(gg, a + "bn_g").relu_()
            l = l + L
            g = g + G
        x = t.cat((l, g), 1)
        for j in [24, 27, 30]:
            x = bn(
                F.conv_transpose2d(
                    x, *W[str(j)], stride=2, padding=1, output_padding=1
                ),
                str(j + 1),
            ).relu_()
        x = conv(x, "34", 1, 3).float().sigmoid()
        x = ((x * mask + (1 - mask) * image) * 255).clip(0, 255)
        return (
            t.isfinite(x).all(),
            x[0].flip(0).permute(1, 2, 0).to(t.uint8).contiguous(),
        )

    s = t.cuda.Stream()
    s.wait_stream(t.cuda.current_stream())
    with t.cuda.stream(s):
        for i in range(4):
            out = run()
    t.cuda.current_stream().wait_stream(s)
    cg = t.cuda.CUDAGraph()
    with t.cuda.graph(cg):
        out = run()

    def infer(a, m):
        A.copy_(t.from_numpy(a))
        M.copy_(t.from_numpy(m))
        cg.replay()
        result = out
        y = result[1].cpu().numpy()
        if not result[0].item():
            raise FloatingPointError("Nonfinite LaMa output")
        return y

    return infer
