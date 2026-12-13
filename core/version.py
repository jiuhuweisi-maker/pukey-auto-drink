#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一版本号与「关于」页面元数据的唯一事实源（Single Source of Truth）。

发版流程：只改本文件里的 APP_VERSION。
控制中心左侧导航底部版本、状态栏、以及「关于」页面全部从这里读取，
前端不再硬编码任何版本字符串。
"""

APP_NAME = "DEMON BAR · BISTRO TRAINER"
APP_SHORT_NAME = "BISTRO TRAINER"
APP_VERSION = "v1.2"
APP_SUB_TITLE = "PUKEY GODDESS SHOT TRICK · CONTROL CENTER"

APP_TAGLINE = (
    "《Pukey Goddess Shot Trick》全自动对局代打 · 11 结局路线规划 · 实时透视控制中心"
)
APP_DISCLAIMER = "仅供个人学习与单机体验辅助使用，请勿用于任何商业或线上对抗场景。"

# 「关于」页面第 2 区块：作者与主页。顺序即展示顺序。
ABOUT_LINKS = (
    {"id": "site", "label": "个人网站", "display": "jiuhuweisi.me", "url": "https://jiuhuweisi.me"},
    {"id": "x", "label": "X (Twitter)", "display": "@WuBistro2", "url": "https://x.com/WuBistro2"},
    {"id": "bilibili", "label": "Bilibili", "display": "B站个人主页", "url": "https://space.bilibili.com/405771812"},
)

# 「关于」页面第 3 区块：赞助。收款码由官网负责弹出，本地不打包任何图片。
SPONSOR_TITLE = "请作者喝杯酒 / 赞助支持"
SPONSOR_HINT = "如果这个工具帮你省了不少时间，欢迎请作者喝杯酒。"
SPONSOR_URL = "https://jiuhuweisi.me/?sponsor=1"

# 只允许用系统默认浏览器打开 http/https，杜绝 file:// 或本地命令被前端注入拉起。
ALLOWED_SCHEMES = ("http://", "https://")


def is_safe_external_url(url: object) -> bool:
    """外链白名单校验：仅接受非空 http(s) 绝对地址。"""
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text or len(text) > 2048:
        return False
    lowered = text.lower()
    return any(lowered.startswith(scheme) for scheme in ALLOWED_SCHEMES)


def app_meta() -> dict:
    """供 WebView2 前端读取的版本与关于信息（纯可序列化结构）。"""
    return {
        "name": APP_NAME,
        "short_name": APP_SHORT_NAME,
        "version": APP_VERSION,
        "sub_title": APP_SUB_TITLE,
        "tagline": APP_TAGLINE,
        "disclaimer": APP_DISCLAIMER,
        "links": [dict(item) for item in ABOUT_LINKS],
        "sponsor": {
            "title": SPONSOR_TITLE,
            "hint": SPONSOR_HINT,
            "url": SPONSOR_URL,
        },
    }
