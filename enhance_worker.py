"""GPU half of "best shot": runs in ComfyUI's Python (it has torch + CUDA + spandrel; the recorder's
Python doesn't). Two modes, so the recorder can align faces in between with OpenCV:

  enhance_worker.py crop IN OUT   denoise (SCUNet), motion deblur (NAFNet-GoPro), 2x detail (Real-ESRGAN)
  enhance_worker.py faces IN... OUT...   restore aligned 512x512 face crops (GFPGAN v1.4)

Runs on the CPU (6 threads) so mining never loses GPU time; about a minute per shot.
"""
import os
import sys

import numpy as np
import torch
from PIL import Image
from spandrel import ModelLoader

HERE = os.path.dirname(os.path.abspath(__file__))
DEBLUR = "NAFNet-GoPro-width64.pth"          # motion deblur, trained on blurred/sharp GoPro pairs
DEV = torch.device(os.environ.get("ENHANCE_DEVICE", "cpu"))   # CPU by default: never steals GPU time from mining
torch.set_num_threads(int(os.environ.get("ENHANCE_THREADS", "6")))


def load(name):
    m = ModelLoader(device=DEV).load_from_file(os.path.join(HERE, "models", name))
    return m.eval()


def to_t(img):
    return torch.from_numpy(np.asarray(img.convert("RGB"), dtype=np.float32) / 255).permute(2, 0, 1)[None].to(DEV)


def to_img(t):
    a = (t[0].clamp(0, 1).permute(1, 2, 0).float().cpu().numpy() * 255).round().astype(np.uint8)
    return Image.fromarray(a)


@torch.inference_mode()
def run_tiled(model, x, tile=512, pad=32, guard=None):
    """Process big images in overlapping tiles so VRAM stays small next to the miner.
    guard: for 1x models, the largest mean change a tile may get; beyond it the tile is kept as it
    was. NAFNet sometimes turns a tile into colour noise (mean change 0.08-0.53 vs <0.01 when fine)."""
    _, _, h, w = x.shape
    s = model.scale
    out = torch.zeros((1, 3, h * s, w * s), device=DEV)
    for y0 in range(0, h, tile):
        for x0 in range(0, w, tile):
            ya, xa = max(0, y0 - pad), max(0, x0 - pad)
            yb, xb = min(h, y0 + tile + pad), min(w, x0 + tile + pad)
            t = x[:, :, ya:yb, xa:xb]
            # pad every tile to a square multiple of 64: NAFNet turned non-square tiles into colour noise
            # (2026-11-04 9:06 best shot); edge-replicate so the padding adds no false edges
            th0, tw0 = t.shape[2], t.shape[3]
            side = -(-max(th0, tw0) // 64) * 64
            t = torch.nn.functional.pad(t, (0, side - tw0, 0, side - th0), mode="replicate")
            r = model(t)[:, :, : th0 * s, : tw0 * s]
            if guard is not None and s == 1 and (r - t[:, :, :th0, :tw0]).abs().mean().item() > guard:
                r = t[:, :, :th0, :tw0]
            oy, ox = (y0 - ya) * s, (x0 - xa) * s
            th, tw = (min(h, y0 + tile) - y0) * s, (min(w, x0 + tile) - x0) * s
            out[:, :, y0 * s:y0 * s + th, x0 * s:x0 * s + tw] = r[:, :, oy:oy + th, ox:ox + tw]
    return out


def main():
    mode, args = sys.argv[1], sys.argv[2:]
    if mode == "crop":
        src, dst = args
        x = to_t(Image.open(src))
        x = run_tiled(load("scunet_color_real_psnr.pth"), x)
        if os.path.isfile(os.path.join(HERE, "models", DEBLUR)):    # undo motion smear (night = long shutter)
            x = run_tiled(load(DEBLUR), x, guard=0.03)
        x = run_tiled(load("RealESRGAN_x2plus.pth"), x)
        to_img(x).save(dst, quality=95)
    elif mode == "faces":
        n = len(args) // 2
        model = load("GFPGANv1.4.pth")
        with torch.inference_mode():
            for src, dst in zip(args[:n], args[n:]):
                x = to_t(Image.open(src).resize((512, 512)))
                y = model(x * 2 - 1)                          # GFPGAN works in [-1, 1]
                y = y[0] if isinstance(y, (tuple, list)) else y
                to_img((y + 1) / 2).save(dst)
    print("ok")


if __name__ == "__main__":
    main()
