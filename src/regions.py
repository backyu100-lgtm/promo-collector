"""캡처할 때 저장한 링크 위치로 '상품 목록' 구역을 찾아낸다.

상품 카드(상품 상세로 가는 이미지 링크)가 가로로 3개 이상 나란히 있는 줄 = 상품 목록 줄.
가까운 줄끼리 묶어서 구역으로 만들고, AI 분석에서는 이 구역을 빼고 배너 쪽만 보낸다.
"""
from __future__ import annotations

import re

PAT = {
    "qoo10": re.compile(r"qoo10\.jp/(g|item)/|/Goods/", re.I),
    "rakuten": re.compile(r"item\.rakuten\.co\.jp/"),
}


def product_bands(links: list[dict], height: int, platform: str, gap: int = 300) -> list[list[int]]:
    pat = PAT.get(platform)
    if not pat or not links:
        return []
    boxes = sorted((l for l in links if pat.search(l["href"]) and 100 <= l["w"] <= 400 and l["h"] >= 100),
                   key=lambda l: l["y"])
    rows, cur = [], []
    for b in boxes:
        if cur and abs(b["y"] - cur[0]["y"]) > 30:
            rows.append(cur)
            cur = []
        cur.append(b)
    if cur:
        rows.append(cur)
    bands: list[list[int]] = []
    for r in rows:
        if len({round(b["x"] / 50) for b in r}) < 3:      # 가로로 3개 이상 나란히 있어야 상품 목록 줄
            continue
        y0, y1 = min(b["y"] for b in r), max(b["y"] + b["h"] for b in r)
        if bands and y0 - bands[-1][1] <= gap:
            bands[-1][1] = max(bands[-1][1], y1)
        else:
            bands.append([y0, y1])
    # 카드 위쪽 여백, 아래쪽 상품명·가격 글씨까지 포함
    return [[max(0, y0 - 60), min(height, y1 + 160)] for y0, y1 in bands]


def keep_regions(height: int, bands: list[list[int]], min_keep: int = 250) -> list[tuple[int, int]]:
    """상품 구역을 뺀 나머지(배너 쪽). 상품 줄 사이 작은 틈(섹션 제목 등)은 버린다."""
    out, y = [], 0
    for y0, y1 in sorted(bands):
        if y0 - y >= min_keep:
            out.append((y, y0))
        y = max(y, y1)
    if height - y >= min_keep:
        out.append((y, height))
    return out or [(0, height)]
