"""Claude로 캡처 상단(배너 구역)을 분석 — 결재함에서 승인된 것만 실행된다."""
from __future__ import annotations

import base64
import io
import json
import os
import re
from pathlib import Path

from PIL import Image

PROMPT = """당신은 일본 Qoo10·라쿠텐 뷰티 시장을 잘 아는 한국인 이커머스 MD입니다.
첨부한 이미지는 경쟁 브랜드「{brand}」의 {platform} 샵 페이지를 위에서부터 순서대로 자른 캡처입니다 (수집일 {date}, {scope}).
위쪽 배너 구역뿐 아니라 아래쪽 기획세트·상품 구성·가격대·쿠폰 안내까지 페이지 전체 흐름을 보고 판단하세요.
페이지 제목: {title}
맨 위에는 {platform} 사이트 공통 배너가 있을 수 있으니, 브랜드 자체 프로모션과 구분해서 보세요.

아래는 우리 브랜드(셀로라바이)의 상황입니다. 적용점은 이 상황에 맞춰 현실적으로 제안하세요.
---
{context}
---

반드시 아래 JSON 형식으로만 답하세요. 설명 문장이나 코드블록 표시 없이 JSON만 출력합니다.
모든 값은 한국어로 쓰되, 배너에 적힌 일본어 카피는 원문 그대로 인용하세요. 이미지에서 확인되지 않는 내용은 지어내지 말고 "확인 안 됨"이라고 쓰세요.
{{
  "summary": "이 브랜드가 지금 하는 프로모션을 2~3문장으로",
  "overview": {{
    "행사": "행사명 (예: メガ割, 브랜드 자체 이벤트)",
    "기간": "배너에 적힌 기간",
    "할인·쿠폰": "할인율, 쿠폰 금액·조건",
    "사은품·특전": "증정품, 구매 금액별 혜택 등",
    "대표 상품": "가장 밀고 있는 상품",
    "페이지 구성": "위에서 아래로 어떤 순서로 무엇을 보여주는지 (예: 메인 배너 → 쿠폰 → 기획세트 → 랭킹 상품)"
  }},
  "banner": {{
    "메인 카피": ["배너의 핵심 일본어 카피 원문 1~3개"],
    "소구 포인트": ["가격 / 성분 / 랭킹·수상 / 한정 / 인플루언서 / 계절감 등 무엇으로 설득하는지"],
    "디자인": "색감·구성·톤을 한두 문장으로"
  }},
  "evaluation": {{
    "잘한 점": ["구체적으로 2~3개"],
    "아쉬운 점": ["구체적으로 1~2개"]
  }},
  "apply": [
    {{"제안": "셀로라바이가 해볼 만한 것", "이유": "왜 우리에게 맞는지", "난이도": "쉬움/보통/어려움", "비용": "낮음/보통/높음"}}
  ]
}}
apply는 2~3개만, 실제로 바로 해볼 수 있는 것 위주로 쓰세요."""


def _img_block(im: Image.Image) -> dict:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.b64encode(buf.getvalue()).decode()}}


def split_top(imgs: list[Image.Image], top_px: int, piece: int = 2000) -> list[Image.Image]:
    """상단 top_px 영역을 piece 높이 조각으로 다시 나눔 (Claude 이미지 크기에 맞게)."""
    total = sum(im.height for im in imgs)
    h = min(top_px, total)
    canvas = Image.new("RGB", (imgs[0].width, h), "white")
    y = 0
    for im in imgs:
        if y >= h:
            break
        canvas.paste(im, (0, y))
        y += im.height
    return [canvas.crop((0, t, canvas.width, min(t + piece, h))) for t in range(0, h, piece)]


def analyze(imgs: list[Image.Image], meta: dict, cfg: dict, root: Path) -> dict:
    import anthropic

    ac = cfg.get("ai", {})
    ctx_path = root / ac.get("context_file", "ai_context.md")
    context = ctx_path.read_text(encoding="utf-8") if ctx_path.exists() else "(정보 없음)"
    context = "\n".join(l for l in context.splitlines() if not l.startswith("#"))
    total = sum(im.height for im in imgs)
    top = ac.get("top_px", 0) or total            # 0 = 캡처된 페이지 전체
    pieces = split_top(imgs, top)
    scope = f"페이지 전체 {total:,}px" if top >= total else f"맨 위 {top:,}px"
    text = PROMPT.format(context=context.strip(), scope=scope, **meta)
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=ac.get("model", "claude-sonnet-5-5"),
        max_tokens=ac.get("max_tokens", 3000),
        messages=[{"role": "user", "content": [_img_block(p) for p in pieces] + [{"type": "text", "text": text}]}],
    )
    raw = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        result = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except Exception:
        result = {"summary": raw[:1500]}
    usage = getattr(resp, "usage", None)
    return {"result": result, "model": ac.get("model", "claude-sonnet-5-5"),
            "tokens": {"in": getattr(usage, "input_tokens", 0), "out": getattr(usage, "output_tokens", 0)}}


def available() -> bool:
    return bool((os.environ.get("ANTHROPIC_API_KEY") or "").strip())
