#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 Bistro Trainer 的 exe 图标（深紫底 + 高脚杯 + 骰子 + 酒液）。

产物：packaging/app.ico（多尺寸 16/32/48/64/128/256，Windows 资源管理器/任务栏都清晰）。
无第三方素材依赖，仅用 Pillow 绘制；可重复运行覆盖。
"""

import math
import os
from PIL import Image, ImageDraw, ImageFilter

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.ico")
S = 256  # 主画布尺寸


def build_icon() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 圆角深紫底（呼应游戏洋红/酒诡主题）
    bg = (46, 20, 78, 255)
    d.rounded_rectangle((8, 8, S - 8, S - 8), radius=48, fill=bg)

    # 内描边（洋红高光）
    d.rounded_rectangle((16, 16, S - 16, S - 16), radius=42,
                        outline=(214, 92, 255, 255), width=6)

    # 高脚酒杯：杯身（上宽下窄的梯形）+ 杯梗 + 底座
    glass = (245, 238, 255, 255)
    wine = (224, 60, 140, 255)      # 洋红酒液
    wine_hi = (255, 130, 190, 255)  # 高光

    # 杯身轮廓点
    bowl_top_l, bowl_top_r = 88, 168
    bowl_bot_l, bowl_bot_r = 112, 144
    bowl_top_y, bowl_bot_y = 72, 150
    # 酒液（杯身下部 60%）
    wine_y = 108
    wine_poly = [
        (bowl_top_l + (wine_y - bowl_top_y) * (bowl_bot_l - bowl_top_l) // (bowl_bot_y - bowl_top_y), wine_y),
        (bowl_top_r - (wine_y - bowl_top_y) * (bowl_top_r - bowl_bot_r) // (bowl_bot_y - bowl_top_y), wine_y),
        (bowl_bot_r, bowl_bot_y), (bowl_bot_l, bowl_bot_y),
    ]
    d.polygon(wine_poly, fill=wine)
    # 酒面高光
    d.line((wine_poly[0][0] + 3, wine_y + 2, wine_poly[1][0] - 3, wine_y + 2), fill=wine_hi, width=3)
    # 杯身描边
    d.line((bowl_top_l, bowl_top_y, bowl_bot_l, bowl_bot_y), fill=glass, width=7)
    d.line((bowl_top_r, bowl_top_y, bowl_bot_r, bowl_bot_y), fill=glass, width=7)
    d.line((bowl_top_l, bowl_top_y, bowl_top_r, bowl_top_y), fill=glass, width=7)
    d.line((bowl_bot_l, bowl_bot_y, bowl_bot_r, bowl_bot_y), fill=glass, width=7)
    # 杯梗 + 底座
    d.line((128, bowl_bot_y, 128, 198), fill=glass, width=9)
    d.line((100, 200, 156, 200), fill=glass, width=10)
    # 杯口高光点
    d.ellipse((bowl_top_l - 3, bowl_top_y - 4, bowl_top_l + 5, bowl_top_y + 4), fill=(255, 255, 255, 255))

    # 骰子（右下角，白色圆角方块 + 点数）
    dice = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dice)
    dd.rounded_rectangle((2, 2, 62, 62), radius=14, fill=(250, 250, 252, 255),
                         outline=(120, 90, 160, 255), width=3)
    pip = (60, 24, 110, 255)
    for cx, cy in ((18, 18), (46, 18), (32, 32), (18, 46), (46, 46)):
        dd.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=pip)
    dice = dice.rotate(-14, resample=Image.Resampling.BICUBIC, expand=False)
    img.alpha_composite(dice, (156, 150))

    # 轻微发光
    glow = img.filter(ImageFilter.GaussianBlur(6))
    glow.putalpha(glow.getchannel("A").point(lambda a: int(a * 0.18)))
    out = Image.alpha_composite(glow, img)
    return out.convert("RGBA")


def main():
    icon = build_icon()
    sizes = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    icon.save(OUT, format="ICO", sizes=sizes)
    print("wrote", OUT, os.path.getsize(OUT), "bytes, sizes", [s[0] for s in sizes])


if __name__ == "__main__":
    main()
