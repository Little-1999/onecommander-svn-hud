# -*- coding: utf-8 -*-
"""生成右键菜单用的三个小图标（copy.ico / copy-stem.ico / link.ico）。

一次性脚本：改了图标重跑一次，产物在 assets/ 下，打包时随 SvnClip 一起拷。
    python make_icons.py
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw

S = 256                      # 先画大图再缩，边缘干净
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
SIZES = [(16, 16), (20, 20), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


def _canvas(bg: str) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.24), fill=bg)
    return img, d


def draw_copy(bg: str, fg: str = "#FFFFFF") -> Image.Image:
    """两张叠在一起的纸 = 复制（后面那张被前面那张用底色描边分开）。"""
    img, d = _canvas(bg)
    back = [int(S * 0.34), int(S * 0.12), int(S * 0.80), int(S * 0.58)]
    front = [int(S * 0.20), int(S * 0.32), int(S * 0.66), int(S * 0.86)]
    d.rounded_rectangle(back, radius=int(S * 0.07), fill=fg)
    # 先用底色给前面那张描一圈，把两张纸分开
    pad = int(S * 0.045)
    d.rounded_rectangle([front[0] - pad, front[1] - pad, front[2] + pad, front[3] + pad],
                        radius=int(S * 0.10), fill=bg)
    d.rounded_rectangle(front, radius=int(S * 0.07), fill=fg)
    # 前面那张纸上加两道横线，小尺寸下更像“文件”
    for y in (0.50, 0.62, 0.74):
        d.line([int(S * 0.30), int(S * y), int(S * 0.56), int(S * y)],
               fill=bg, width=max(2, int(S * 0.04)))
    return img


def draw_link(bg: str, fg: str = "#FFFFFF") -> Image.Image:
    """地球 = URL / 链接。"""
    img, d = _canvas(bg)
    cx, cy, r = S / 2, S / 2, S * 0.30
    w = max(3, int(S * 0.055))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=fg, width=w)
    # 经线
    d.ellipse([cx - r * 0.45, cy - r, cx + r * 0.45, cy + r], outline=fg, width=w)
    # 纬线
    d.line([cx - r, cy, cx + r, cy], fill=fg, width=w)
    return img


def save(img: Image.Image, name: str):
    os.makedirs(OUT, exist_ok=True)
    p = os.path.join(OUT, name)
    img.save(p, format="ICO", sizes=SIZES)
    print("wrote", p, os.path.getsize(p), "bytes")


if __name__ == "__main__":
    save(draw_copy("#2563EB"), "copy.ico")        # 含后缀：蓝
    save(draw_copy("#0E7490"), "copy-stem.ico")   # 不含后缀：青
    save(draw_link("#16A34A"), "link.ico")        # SVN 链接：绿
