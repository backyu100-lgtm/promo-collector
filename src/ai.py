"""캡처 AI 분석.

- 기본 분석: Gemini (무료) — 새 행사·배너 교체가 잡히면 수집 때 자동으로, 또는 버튼으로
- 심층 분석: Claude (유료) — 결재함에서 승인하거나 버튼으로 요청한 것만
상품 목록(상품 카드가 줄지어 있는 부분)은 빼고 배너·기획 영역만 이어 붙여 보낸다.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import time

import requests
from PIL import Image, ImageDraw

from . import regions

COMMON = """당신은 일본 Qoo10·라쿠텐 뷰티 시장을 잘 아는 한국인 이커머스 MD입니다.
첨부한 이미지는 경쟁 브랜드「{brand}」의 {platform} 샵 페이지를 위에서부터 순서대로 자른 캡처입니다 (수집일 {date}, {scope}).
페이지 제목: {title}
상품 목록(상품 카드가 줄지어 있는 부분)은 빼고 배너·기획세트·쿠폰 안내 같은 프로모션 영역만 잘라 보냈습니다.
맨 위에는 {platform} 사이트 공통 배너가 있을 수 있으니, 브랜드 자체 프로모션과 구분해서 보세요.

[중요] 이 캡처는 PC 화면이지만, 실제 고객 대부분은 스마트폰(앱·모바일웹)으로 봅니다. 모든 평가는 '스마트폰으로 보는 고객' 기준으로 하세요.
- QR코드처럼 PC에서만 의미 있는 요소는 스마트폰 고객에게 쓸모가 없습니다(자기 폰으로 자기 폰 화면을 찍을 수 없음). 이런 요소를 잘한 점으로 꼽지 말고, 오히려 '모바일에서는 버튼·링크가 필요'처럼 아쉬운 점으로 보세요.
- 마우스 오버, PC 옆 메뉴·윙배너처럼 모바일에 없는 것은 평가에서 빼세요.
- 글씨 크기·정보 밀도는 폭이 좁은 스마트폰 화면에서 읽힐지를 기준으로 판단하세요.
- 잘한 점은 '이 요소가 있다'가 아니라 '이것이 고객의 구매·재방문을 실제로 어떻게 늘리는지'까지 따져서, 효과가 분명한 것만 쓰세요.

아래는 우리 브랜드(셀로라바이)의 상황입니다. 적용점은 이 상황에 맞춰 현실적으로 제안하세요.
---
{context}
---
반드시 JSON만 출력하세요(설명 문장·코드블록 표시 없이). 값은 한국어로 쓰되 배너의 일본어 카피는 원문 그대로 인용하세요.
이미지에서 확인되지 않는 내용은 지어내지 말고 "확인 안 됨"이라고 쓰세요.
"""

BASIC = COMMON + """
{{
  "summary": "이 브랜드가 지금 하는 프로모션을 2~3문장으로",
  "overview": {{
    "행사": "행사명 (예: メガ割, 브랜드 자체 이벤트)",
    "기간": "배너에 적힌 기간",
    "할인·쿠폰": "할인율, 쿠폰 금액·조건",
    "사은품·특전": "증정품, 구매 금액별 혜택 등",
    "대표 상품": "가장 밀고 있는 상품",
    "페이지 구성": "위에서 아래로 무엇을 어떤 순서로 보여주는지"
  }},
  "banner": {{
    "메인 카피": ["핵심 일본어 카피 원문 1~3개"],
    "소구 포인트": ["가격 / 성분 / 랭킹·수상 / 한정 / 인플루언서 / 계절감 등"],
    "디자인": "색감·구성·톤을 한두 문장으로"
  }},
  "evaluation": {{"잘한 점": ["2~3개"], "아쉬운 점": ["1~2개"]}},
  "평점": {{
    "총점": 0,
    "등급": "S(90↑)/A(80↑)/B(70↑)/C(60↑)/D",
    "항목": [
      {{"이름": "혜택 매력도", "점수": 0, "만점": 25, "이유": "할인·사은품·쿠폰이 고객에게 얼마나 매력적인지 한 줄"}},
      {{"이름": "전달력", "점수": 0, "만점": 25, "이유": "무엇을 언제 얼마에 살 수 있는지 한눈에 들어오는지(모바일·큰 글씨 포함) 한 줄"}},
      {{"이름": "구매 동기·긴급성", "점수": 0, "만점": 20, "이유": "지금 사야 할 이유(기간·한정·가격 인상 등)가 근거 있게 제시되는지 한 줄"}},
      {{"이름": "객단가 설계", "점수": 0, "만점": 15, "이유": "세트·금액대 특전 등으로 한 번에 더 담게 만드는지 한 줄"}},
      {{"이름": "브랜드 신뢰·일관성", "점수": 0, "만점": 15, "이유": "브랜드 톤 유지, 과장·근거 없는 표기 여부 한 줄"}}
    ]
  }},
  "apply": [{{"제안": "셀로라바이가 해볼 만한 것", "이유": "왜 우리에게 맞는지", "난이도": "쉬움/보통/어려움", "비용": "낮음/보통/높음"}}]
}}
apply는 2~3개만. 평점의 총점은 항목 점수의 합이고, 점수는 짜게(평범하면 60점대) 매기세요."""

DEEP = COMMON + """
이번에는 심층 분석입니다. 겉으로 보이는 정리를 넘어서, 이 프로모션이 왜 이렇게 짜였는지 의도를 읽고
셀로라바이가 다음 행사에서 바로 실행할 수 있는 수준까지 구체적으로 제안하세요.
{basic}
{{
  "summary": "핵심 결론 3문장",
  "전략 해석": "이 프로모션이 노리는 목표(신규 유입·객단가·재구매·재고 소진·랭킹 등)와 그렇게 본 근거",
  "평가": {{"잘한 점": ["구체적으로 2~4개"], "아쉬운 점": ["구체적으로 2~3개"]}},
  "평점": {{
    "총점": 0,
    "등급": "S(90↑)/A(80↑)/B(70↑)/C(60↑)/D",
    "항목": [
      {{"이름": "혜택 매력도", "점수": 0, "만점": 25, "이유": "할인·사은품·쿠폰이 고객에게 얼마나 매력적인지 한 줄"}},
      {{"이름": "전달력", "점수": 0, "만점": 25, "이유": "무엇을 언제 얼마에 살 수 있는지 한눈에 들어오는지(모바일·큰 글씨 포함) 한 줄"}},
      {{"이름": "구매 동기·긴급성", "점수": 0, "만점": 20, "이유": "지금 사야 할 이유(기간·한정·가격 인상 등)가 근거 있게 제시되는지 한 줄"}},
      {{"이름": "객단가 설계", "점수": 0, "만점": 15, "이유": "세트·금액대 특전 등으로 한 번에 더 담게 만드는지 한 줄"}},
      {{"이름": "브랜드 신뢰·일관성", "점수": 0, "만점": 15, "이유": "브랜드 톤 유지, 과장·근거 없는 표기 여부 한 줄"}}
    ]
  }},
  "혜택 설계": {{
    "구조": "할인·쿠폰·사은품·세트가 어떻게 맞물려 있는지",
    "고객 체감": "고객이 느끼는 실질 혜택",
    "브랜드 부담 추정": "브랜드가 감수하는 비용·마진 부담을 추정 (근거와 함께)"
  }},
  "카피 해부": [{{"카피": "일본어 원문", "역할": "후킹/신뢰/긴급성/가치 설명 등", "왜 먹히는지": "설명"}}],
  "페이지 동선": "위에서 아래로의 흐름과 각 구간의 의도",
  "셀로라바이 실행안": [{{
    "제목": "짧게",
    "무엇을": "구체적으로 무엇을 하는지",
    "일본어 카피 예시": "실제로 배너에 쓸 수 있는 일본어 카피 1~2줄",
    "배너 구성": "배너에 무엇을 어떤 순서로 넣을지",
    "필요한 것": "준비물·리소스",
    "예상 효과": "기대 효과",
    "난이도": "쉬움/보통/어려움",
    "비용": "낮음/보통/높음"
  }}],
  "주의점": ["따라 할 때 조심할 점 1~3개"]
}}
카피 해부는 2~4개, 실행안은 2~3개. 평점의 총점은 항목 점수의 합이고, 점수는 짜게(평범하면 60점대) 매기세요."""


class QuotaExhausted(RuntimeError):
    """무료 한도 소진 — 남은 건은 건드리지 않고 멈춘다."""


def _jpeg(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def banner_pieces(imgs: list[Image.Image], keep: list[tuple[int, int]], piece: int = 2000) -> list[Image.Image]:
    """배너 쪽 구역만 이어 붙여 piece 높이로 자름. 구역이 끊긴 자리에는 회색 선을 넣어 표시."""
    total = sum(im.height for im in imgs)
    full = Image.new("RGB", (imgs[0].width, total), "white")
    y = 0
    for im in imgs:
        full.paste(im, (0, y))
        y += im.height
    parts = [full.crop((0, a, full.width, min(b, total))) for a, b in keep if a < total]
    sep = 24
    h = sum(p.height for p in parts) + sep * (len(parts) - 1)
    canvas = Image.new("RGB", (full.width, h), "white")
    y = 0
    for i, p in enumerate(parts):
        if i:
            ImageDraw.Draw(canvas).rectangle([0, y, full.width, y + sep - 1], fill=(150, 150, 150))
            y += sep
        canvas.paste(p, (0, y))
        y += p.height
    cuts = list(range(0, h, piece)) + [h]
    if len(cuts) > 2 and cuts[-1] - cuts[-2] < 300:   # 마지막 조각이 너무 짧으면 앞 조각에 붙임
        cuts.pop(-2)
    return [canvas.crop((0, a, canvas.width, b)) for a, b in zip(cuts, cuts[1:])]


def _prepare(imgs, meta, cfg, root):
    ac = cfg.get("ai", {})
    ctx_path = root / ac.get("context_file", "ai_context.md")
    context = ctx_path.read_text(encoding="utf-8") if ctx_path.exists() else "(정보 없음)"
    context = "\n".join(l for l in context.splitlines() if not l.startswith("#")).strip()
    total = sum(im.height for im in imgs)
    top = min(ac.get("top_px", 0) or total, total)   # 0 = 캡처된 페이지 전체
    keep = [(0, top)]
    bands = meta.get("bands") or []
    if ac.get("exclude_products", True) and bands:
        keep = [(a, min(b, top)) for a, b in regions.keep_regions(total, bands) if a < top]
    pieces = banner_pieces(imgs, keep)
    kept = sum(b - a for a, b in keep)
    scope = (f"상품 목록을 뺀 배너 영역 {kept:,}px, 원래 페이지 {total:,}px" if kept < top
             else f"페이지 {'전체 ' if top >= total else '맨 위 '}{top:,}px")
    note = scope + (". 회색 가로선은 상품 목록을 잘라낸 자리" if kept < top else "")
    fields = {k: meta.get(k, "") for k in ("brand", "platform", "date", "title")}
    return pieces, scope, note, context, fields


def _parse(raw: str) -> dict:
    raw = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.M).strip()
    try:
        return json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except Exception:
        return {"summary": raw[:1500] or "(응답 없음)"}


_LITE = {"on": False}   # 기본 모델이 계속 막히면 그 실행 동안은 가벼운 모델로 전환


def _small(im: Image.Image, width: int = 1000) -> Image.Image:
    """Gemini에 보낼 때는 조금 줄여서 보냄 (토큰·한도 절약, 배너 글씨는 충분히 읽힘)."""
    if im.width <= width:
        return im
    return im.resize((width, round(im.height * width / im.width)))


def _why429(text: str) -> str:
    m = re.search(r'"quotaId":\s*"([^"]+)"', text) or re.search(r'"quotaMetric":\s*"([^"]+)"', text)
    return m.group(1) if m else "알 수 없음"


def basic(imgs, meta, cfg, root) -> dict:
    """Gemini 기본 분석 (무료 등급)."""
    ac = cfg.get("ai", {})
    pieces, scope, note, context, f = _prepare(imgs, meta, cfg, root)
    cap = ac.get("gemini_max_pieces", 6)            # 너무 길면 응답이 3분 넘게 걸려서 앞쪽 조각만
    if len(pieces) > cap:
        pieces = pieces[:cap]
        scope += f" 중 앞쪽 {cap * 2000:,}px"
        note = scope
    text = BASIC.format(context=context, scope=note, **f)
    parts = [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(_jpeg(_small(p))).decode()}} for p in pieces]
    parts.append({"text": text})
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}}
    main_model = ac.get("gemini_model", "gemini-flash-latest")
    lite_model = ac.get("gemini_fallback_model") or ""
    last = ""
    for attempt in range(6 if lite_model else 4):
        model = lite_model if _LITE["on"] else main_model
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            r = requests.post(url, json=body, timeout=240,
                              headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"].strip()})
        except requests.exceptions.Timeout:
            raise RuntimeError("Gemini 응답이 4분 넘게 없음 (구글 서버 혼잡) — 나중에 다시")
        if r.status_code in (429, 503):
            why = _why429(r.text) if r.status_code == 429 else "구글 서버 혼잡(503)"
            last = why
            if re.search(r"PerDay|per day|daily", why + r.text, re.I):
                if not _LITE["on"] and lite_model:
                    _LITE["on"] = True
                    print(f"    ⚠ {model} 하루 한도 소진 → {lite_model}로 바꿔서 계속", flush=True)
                    continue
                raise QuotaExhausted(f"Gemini 무료 하루 한도를 다 썼어요 ({why}) — 내일 다시")
            if attempt == (1 if r.status_code == 503 else 2) and not _LITE["on"] and lite_model:
                _LITE["on"] = True
                print(f"    ⚠ {model}이 계속 막혀서 {lite_model}로 바꿔서 계속 ({why})", flush=True)
                continue
            m = re.search(r'"retryDelay":\s*"(\d+)', r.text)
            wait = min(int(m.group(1)) + 3, 90) if m else ((30 + 30 * attempt) if r.status_code == 503 else 65)
            print(f"    ⏳ Gemini {'바쁨' if r.status_code == 503 else '한도'}({why}) — {wait}초 기다렸다 다시", flush=True)
            time.sleep(wait)
            continue
        r.raise_for_status()
        cands = r.json().get("candidates") or []
        raw = "".join(p.get("text", "") for p in (cands[0].get("content", {}).get("parts", []) if cands else []))
        return {"result": _parse(raw), "model": model, "scope": scope}
    raise QuotaExhausted("Gemini 구글 서버가 계속 바빠요(503) — 잠시 뒤 다시" if "503" in last
                         else f"Gemini 무료 한도에 계속 걸려요({last}) — 잠시 뒤 다시")


def deep(imgs, meta, cfg, root, basic_result: dict | None = None) -> dict:
    """Claude 심층 분석 (유료)."""
    import anthropic
    ac = cfg.get("ai", {})
    pieces, scope, note, context, f = _prepare(imgs, meta, cfg, root)
    ref = ""
    if basic_result:
        ref = ("참고로 다른 AI가 먼저 한 기본 분석입니다. 틀린 곳이 있으면 이미지 기준으로 바로잡으세요:\n"
               + json.dumps(basic_result, ensure_ascii=False)[:3000] + "\n")
    text = DEEP.format(context=context, basic=ref, scope=note, **f)
    model = ac.get("model", "claude-sonnet-5-5")
    blocks = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                           "data": base64.b64encode(_jpeg(p)).decode()}} for p in pieces]
    resp = anthropic.Anthropic().messages.create(
        model=model, max_tokens=ac.get("max_tokens", 4000),
        messages=[{"role": "user", "content": blocks + [{"type": "text", "text": text}]}])
    raw = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    u = getattr(resp, "usage", None)
    return {"result": _parse(raw), "model": model, "scope": scope,
            "tokens": {"in": getattr(u, "input_tokens", 0), "out": getattr(u, "output_tokens", 0)}}


def has_gemini() -> bool:
    return bool((os.environ.get("GEMINI_API_KEY") or "").strip())


def has_claude() -> bool:
    return bool((os.environ.get("ANTHROPIC_API_KEY") or "").strip())
