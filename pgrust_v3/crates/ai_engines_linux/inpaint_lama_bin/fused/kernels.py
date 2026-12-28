import torch as t, triton, triton.language as tl


def _check_image(x):
    if (
        x.ndim != 4
        or x.shape[0] != 1
        or not x.is_cuda
        or x.dtype != t.float16
        or not x.is_contiguous(memory_format=t.channels_last)
    ):
        raise ValueError("expected batch-one channels-last CUDA fp16 image")


@triton.jit
def _pad(
    X,
    Y,
    H: tl.constexpr,
    W: tl.constexpr,
    C: tl.constexpr,
    P: tl.constexpr,
    B: tl.constexpr,
):
    k = tl.program_id(0) * B + tl.arange(0, B)
    y = k // (C * (W + 2 * P)) - P
    x = k // C % (W + 2 * P) - P
    iy = tl.minimum(tl.abs(y), 2 * H - 2 - y)
    ix = tl.minimum(tl.abs(x), 2 * W - 2 - x)
    valid = k < (H + 2 * P) * (W + 2 * P) * C
    tl.store(Y + k, tl.load(X + (iy * W + ix) * C + k % C, valid), valid)


def pad(x, p):
    _check_image(x)
    _, c, h, w = x.shape
    if not 0 < p < min(h, w):
        raise ValueError("invalid reflection padding")
    y = t.empty(
        (1, c, h + 2 * p, w + 2 * p),
        device=x.device,
        dtype=x.dtype,
        memory_format=t.channels_last,
    )
    _pad[(triton.cdiv(y.numel(), 512),)](x, y, h, w, c, p, 512)
    return y


@triton.jit
def _bn(X, Z, R, S, U, M, Y, N: tl.constexpr, C: tl.constexpr, B: tl.constexpr):
    k = tl.program_id(0) * B + tl.arange(0, B)
    v = k < N
    x = tl.load(X + k, v)
    if Z is not None:
        x = (x + tl.load(Z + k, v)).to(tl.float16)
    f = (x.to(tl.float32) - tl.load(M + k % C)) * tl.load(S + k % C) + tl.load(
        U + k % C
    )
    y = tl.maximum(f, 0.0).to(tl.float16)
    if R is not None:
        y = y + tl.load(R + k, v)
    tl.store(Y + k, y, v)


def bn(x, s, u, m, z=None, r=None):
    _check_image(x)
    for other in (z, r):
        if other is not None:
            _check_image(other)
            if other.shape != x.shape or other.device != x.device:
                raise ValueError("invalid residual shape or device")
    for param in (s, u, m):
        if (
            param.device != x.device
            or param.shape != (x.shape[1],)
            or param.dtype != t.float32
            or not param.is_contiguous()
        ):
            raise ValueError("invalid batch normalization parameters")
    y = t.empty_like(x)
    _bn[(triton.cdiv(y.numel(), 512),)](x, z, r, s, u, m, y, y.numel(), x.shape[1], 512)
    return y
