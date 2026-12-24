"""프로모션 수집기 — 브랜드 샵 페이지를 위에서 아래까지 캡처해서 조각으로 저장.

python collector.py                 # config.yaml 의 모든 브랜드
python collector.py --only anua     # 특정 브랜드만 (테스트용)

구글 드라이브 키가 있으면 드라이브에, 없으면 docs/tiles/ 에 저장(로컬 테스트용).
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import yaml
from PIL import Image
from playwright.sync_api import sync_playwright

from src import drive as drv
from src import vault
from src import ai as aimod
from src import regions

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
KST = dt.timezone(dt.timedelta(hours=9))

CLOSE_POPUPS_JS = r"""
() => {
  const words = ['閉じる','×','✕','CLOSE','Close','今後表示しない','今日は表示しない'];
  let n = 0;
  for (const el of document.querySelectorAll('button, a, span, div')) {
    const t = (el.innerText || el.getAttribute('aria-label') || '').trim();
    if (t.length <= 12 && words.some(w => t === w || t.startsWith(w))) {
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      if (r.width > 0 && r.height > 0 && cs.visibility !== 'hidden') {
        let p = el, fixed = false;
        for (let i = 0; i < 8 && p; i++, p = p.parentElement) {
          const pos = getComputedStyle(p).position;
          if (pos === 'fixed' || pos === 'absolute') { fixed = true; break; }
        }
        if (fixed) { el.click(); n++; }
      }
    }
  }
  return n;
}
"""

# 화면에 고정된 헤더·버튼이 조각마다 반복 찍히지 않게, 고정 요소를 페이지 맨 위에 붙여둔다
UNFIX_JS = r"""
() => {
  let n = 0;
  for (const el of document.querySelectorAll('body *')) {
    const pos = getComputedStyle(el).position;
    if (pos === 'fixed' || pos === 'sticky') {
      const r = el.getBoundingClientRect();
      const W = window.innerWidth;
      const side = r.width < W * 0.2 && (r.left > W * 0.75 || r.right < W * 0.25);
      if (side || r.top > window.innerHeight / 2 || r.height > window.innerHeight * 0.8) {   // 옆 윙배너(플랫폼이 수시로 바꿈)도 숨김
        el.style.setProperty('display', 'none', 'important');   // 하단 고정 버튼·전체 덮개는 숨김
      } else {
        el.style.setProperty('position', 'absolute', 'important');
      }
      n++;
    }
  }
  return n;
}
"""

INFO_JS = r"""
(maxH) => {
  const H = Math.min(document.documentElement.scrollHeight, document.body.scrollHeight || 1e9, maxH);
  const alts = [];
  for (const img of document.images) {
    const r = img.getBoundingClientRect();
    const y = r.top + window.scrollY;
    if (y < 4000 && r.width > 200) alts.push(img.alt || '', img.title || '');
  }
  const links = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    const href = a.href;
    if (!href.startsWith('http')) continue;
    const r = a.getBoundingClientRect();
    const y = r.top + window.scrollY, x = r.left + window.scrollX;
    if (r.width < 40 || r.height < 30 || y > H) continue;
    const k = href + '|' + Math.round(x / 20) + '|' + Math.round(y / 20);
    if (seen.has(k)) continue;
    seen.add(k);
    links.push({ x: Math.round(x), y: Math.round(y), w: Math.round(r.width), h: Math.round(r.height), href });
    if (links.length >= 400) break;
  }
  // 날마다 바뀌는 숫자(팔로워 수·리뷰 수·상품 수·장바구니 쿠폰)는 중복 판정에서 가린다
  const masks = [];
  const vol = /フォロワー\s*[\d,]+|[(（]\s*[\d,]+\s*件\s*[)）]|全ての商品\s*\(\s*\d+\s*\)|^[:：\s]*\d[\d,]*\s*(円|%)$/;
  for (const el of document.querySelectorAll('body *')) {
    if (el.children.length > 3) continue;
    const t = (el.innerText || '').trim();
    if (!t || t.length > 40 || !vol.test(t)) continue;
    const rg = document.createRange();
    rg.selectNodeContents(el);
    const r = rg.getBoundingClientRect();   // 글자가 차지한 부분만
    if (r.width <= 0 || r.height <= 0 || r.width > 600 || r.top + window.scrollY > H) continue;
    masks.push([Math.round(r.left + window.scrollX) - 6, Math.round(r.top + window.scrollY) - 4,
                Math.round(r.width) + 12, Math.round(r.height) + 8]);
    if (masks.length >= 300) break;
  }
  return {
    masks,
    height: Math.round(H),
    title: document.title,
    text: (document.body.innerText || '').slice(0, 4000),
    alts: alts.join(' ').slice(0, 4000),
    links,
  };
}
"""


def load_config():
    cfg = yaml.safe_load(Path(os.environ.get("CONFIG", ROOT / "config.yaml")).read_text(encoding="utf-8"))
    if "platforms" not in cfg:   # 브랜드 목록은 뷰어에서 고치는 docs/brands.json
        cfg["platforms"] = json.loads((DOCS / "brands.json").read_text(encoding="utf-8"))["platforms"]
    return cfg


def data_path(pw):
    return DOCS / "data" / ("captures.enc.json" if pw else "captures.json")


def load_data(pw):
    p = data_path(pw)
    if not p.exists():
        return {"captures": []}
    txt = p.read_text(encoding="utf-8")
    return vault.decrypt(txt, pw) if pw else json.loads(txt)


def save_data(data, cfg, pw):
    data["platforms"] = {k: {"label": v["label"],
                             "brands": [{"id": b["id"], "name": b["name"], "url": b["url"]} for b in v["brands"]]}
                         for k, v in cfg["platforms"].items()}
    data["updated"] = dt.datetime.now(KST).isoformat(timespec="minutes")
    p = data_path(pw)
    p.parent.mkdir(parents=True, exist_ok=True)
    if pw:
        p.write_text(vault.encrypt(data, pw), encoding="utf-8")
    else:
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    # 뷰어가 어느 파일을 읽을지 알 수 있게
    (DOCS / "data" / "meta.json").write_text(json.dumps({"encrypted": bool(pw)}), encoding="utf-8")


def detect_promo(info, rules):
    hay = " ".join([info["title"], info["alts"], info["text"][:2500]])
    for r in rules or []:
        if any(k.lower() in hay.lower() for k in r["keywords"]):
            return r["name"]
    return "상시"


def dhash(img: Image.Image) -> int:
    g = img.convert("L").resize((17, 16))
    px = list(g.tobytes())
    bits = 0
    for row in range(16):
        for col in range(16):
            bits = (bits << 1) | (px[row * 17 + col] > px[row * 17 + col + 1])
    return bits


def bits(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


# 플랫폼 공통 머리글(라쿠텐은 위쪽 광고 띠 포함)은 브랜드와 상관없이 바뀌어서 비교에서 뺀다
HEADER_PX = {"qoo10": 45, "rakuten": 150}


def apply_masks(imgs: list[Image.Image], masks: list, header: int = 0) -> list[Image.Image]:
    """페이지 좌표의 가림 상자를 조각들에 흰색으로 칠한 사본."""
    from PIL import ImageDraw
    out, top = [], 0
    for im in imgs:
        im = im.copy()
        dr = ImageDraw.Draw(im)
        if header > top:
            dr.rectangle((0, 0, im.width, min(im.height, header - top)), fill="white")
        for x, y, w, h in masks or []:
            if y + h > top and y < top + im.height:
                dr.rectangle((x, y - top, x + w, y - top + h), fill="white")
        out.append(im)
        top += im.height
    return out


def product_tiles(rec: dict, n: int, seg: int, ratio: float = 0.25) -> set[int]:
    """상품 목록 구역이 많이 걸친 조각 번호 (가격·순위·품절이 매일 바뀌어서 본문 비교에서 뺀다)."""
    bands = rec.get("product_bands") or []
    if isinstance(bands, str):
        import ast
        bands = ast.literal_eval(bands)
    H = int(rec.get("height") or n * seg)
    out = set()
    for i in range(n):
        a, b = i * seg, min((i + 1) * seg, H)
        if sum(max(0, min(b, y1) - max(a, y0)) for y0, y1 in bands) >= ratio * max(1, b - a):
            out.add(i)
    return out


def stack_top(imgs: list[Image.Image], top_px: int, width: int = 320) -> Image.Image | None:
    """상단 top_px 영역만 이어 붙여 작게 줄인 그림 (배너 구역 비교용)."""
    total = sum(im.height for im in imgs)
    if total < top_px:
        return None
    canvas = Image.new("RGB", (imgs[0].width, top_px), "white")
    y = 0
    for im in imgs:
        if y >= top_px:
            break
        canvas.paste(im, (0, y))
        y += im.height
    # 양옆 12%는 비교에서 뺀다: 플랫폼 윙배너·퀵메뉴가 수시로 바뀌어서 배너 교체로 오판하지 않게
    m = round(canvas.width * 0.12)
    canvas = canvas.crop((m, 0, canvas.width - m, top_px))
    return canvas.resize((width, round(top_px * width / canvas.width)))


def webp_roundtrip(im: Image.Image, q: int) -> Image.Image:
    """비교 전 같은 압축을 거쳐서 압축 잡음 때문에 '바뀜'으로 나오지 않게."""
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=q)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


def top_changed(prev_top: Image.Image | None, cur_top: Image.Image | None, cc: dict) -> bool:
    """상단을 띠(원래 크기 약 500px)로 나눠, 한 띠라도 눈에 띄게 달라지면 바뀐 것으로 본다."""
    if prev_top is None or cur_top is None or prev_top.size != cur_top.size:
        return True
    w, h = cur_top.size
    band = max(1, round(500 * w / 1280))
    pa, ca = prev_top.tobytes(), cur_top.tobytes()
    limit = cc.get("top_sensitivity", 0.001)
    for y0 in range(0, h, band):
        y1 = min(h, y0 + band)
        diff = 0
        for i in range(y0 * w * 3, y1 * w * 3, 3):
            if abs(pa[i] - ca[i]) + abs(pa[i + 1] - ca[i + 1]) + abs(pa[i + 2] - ca[i + 2]) > 60:
                diff += 1
        if diff / ((y1 - y0) * w) > limit:
            return True
    return False


def load_tiles(rec: dict, drive, limit: int = 6000) -> list[Image.Image]:
    out = []
    for t in rec.get("tiles", []):
        try:
            if t.get("drive") and drive:
                out.append(Image.open(io.BytesIO(drive.download(t["drive"]))).convert("RGB"))
            elif t.get("src"):
                out.append(Image.open(DOCS / t["src"]).convert("RGB"))
            else:
                break
        except Exception:
            break
        if limit and sum(im.height for im in out) >= limit:
            break
    return out


def unchanged(prev: dict, rec: dict, imgs: list[Image.Image], drive, cc: dict) -> tuple[bool, str]:
    """전 수집과 같은 화면인지. 놓치는 것보다 한 번 더 저장하는 쪽을 택한다."""
    if prev.get("promo") != rec["promo"]:
        return False, "행사 분류 바뀜"
    h1, h2 = prev["hashes"], rec["hashes"]
    if abs(len(h1) - len(h2)) > 1:
        return False, "페이지 길이 바뀜"
    top_px, q = cc.get("top_px", 4000), cc["webp_quality"]
    masks = (rec.get("masks") or []) + (prev.get("masks") or [])
    # 상단 4000px 안에 상품 목록(注目商品 등)이 있으면 그 줄도 가린다 — 상품 사진·리뷰 수가 매일 바뀜
    for r_ in (rec, prev):
        bands = r_.get("product_bands") or []
        if isinstance(bands, str):
            import ast
            bands = ast.literal_eval(bands)
        masks += [[0, y0, cc["width"], y1 - y0] for y0, y1 in bands if y0 < top_px]
    header = HEADER_PX.get(rec["platform"], 0)
    cur_top = stack_top(apply_masks([webp_roundtrip(im, q) for im in imgs], masks, header), top_px)
    prev_top = stack_top(apply_masks(load_tiles(prev, drive), masks, header), top_px)
    if top_changed(prev_top, cur_top, cc):
        return False, "상단 배너 바뀜"
    # 본문: 상품 목록 조각은 빼고, 나머지 조각이 하나라도 눈에 띄게 달라지면 바뀐 것
    seg = cc["segment"]
    skip = product_tiles(prev, len(h1), seg) | product_tiles(rec, len(h2), seg)
    limit = cc.get("body_bits", 16)
    idx = [i for i in range(min(len(h1), len(h2))) if i not in skip]
    if any(bits(h1[i], h2[i]) > limit for i in idx):
        return False, "본문 바뀜"
    return True, ""


def capture(page, url, cc):
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=6000)
    except Exception:
        pass
    page.keyboard.press("Escape")
    page.evaluate(CLOSE_POPUPS_JS)
    # 끝까지 천천히 내려서 늦게 뜨는 이미지까지 다 불러오기
    y = 0
    while y < cc["max_height"]:
        y += cc["scroll_step"]
        page.evaluate(f"window.scrollTo(0, {y})")
        page.wait_for_timeout(cc["scroll_wait_ms"])
        if y > page.evaluate("document.documentElement.scrollHeight"):
            break
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(800)
    page.evaluate(CLOSE_POPUPS_JS)
    page.evaluate(UNFIX_JS)
    info = page.evaluate(INFO_JS, cc["max_height"])
    H, W, seg = info["height"], cc["width"], cc["segment"]
    tiles = []
    for top in range(0, H, seg):
        h = min(seg, H - top)
        if h < 20:
            break
        png = page.screenshot(full_page=True, clip={"x": 0, "y": top, "width": W, "height": h}, type="png")
        tiles.append(Image.open(io.BytesIO(png)).convert("RGB"))
    return info, tiles


def prune_unchanged(data: dict, days: int) -> int:
    """'변화 없음' 기록은 days일이 지나면 지운다. 원본 캡처를 가리킬 뿐이라 드라이브 조각은 건드리지 않음.
    AI 분석이 끝난 기록은 남긴다."""
    if days is None or days < 0:
        return 0
    cut = (dt.datetime.now(KST).date() - dt.timedelta(days=days)).isoformat()
    caps = data["captures"]
    keep = [c for c in caps
            if not (c.get("same_as") and c.get("date", "") < cut
                    and (c.get("ai") or {}).get("status") != "done")]
    n = len(caps) - len(keep)
    data["captures"] = keep
    return n


def delete(ids: set[str], data: dict, drive) -> None:
    """잘못 수집된 캡처 삭제. 원본을 지우면 그 원본과 '같은 화면'으로 기록된 것도 함께 지운다."""
    caps = data["captures"]
    targets = {c["id"] for c in caps if c["id"] in ids}
    targets |= {c["id"] for c in caps if c.get("same_as") in targets}
    missing = ids - {c["id"] for c in caps}
    for c in caps:
        if c["id"] not in targets:
            continue
        label = f"{c['platform']} / {c['brand']} / {c['date']} {c['time']}"
        if c.get("same_as"):
            print(f"🗑 {label} (변화 없음 기록만 삭제)")
            continue
        n = 0
        for t in c.get("tiles", []):
            try:
                if t.get("drive") and drive:
                    drive.trash(t["drive"]); n += 1
                elif t.get("src"):
                    (DOCS / t["src"]).unlink(missing_ok=True); n += 1
            except Exception as e:
                print(f"  ⚠ 조각 삭제 실패: {e}")
        if c.get("thumb"):
            (DOCS / c["thumb"]).unlink(missing_ok=True)
        print(f"🗑 {label} (조각 {n}개 휴지통으로)")
    data["captures"] = [c for c in caps if c["id"] not in targets]
    if missing:
        print(f"이미 없는 캡처: {', '.join(sorted(missing))}")
    print(f"삭제 완료: {len(targets)}건")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="브랜드 id (쉼표로 여러 개)")
    ap.add_argument("--platform", help="qoo10 / rakuten")
    ap.add_argument("--delete", help="삭제할 캡처 id (쉼표로 여러 개)")
    ap.add_argument("--auto", action="store_true", help="예약 실행: 오늘 이미 자동 수집했으면 건너뜀")
    ap.add_argument("--analyze", help="AI 분석 승인된 캡처 id (쉼표로 여러 개)")
    ap.add_argument("--dismiss", help="심층 분석 반려할 캡처 id (쉼표로 여러 개)")
    ap.add_argument("--gemini", help="Gemini 기본 분석할 캡처 id (쉼표로 여러 개)")
    args = ap.parse_args()

    cfg = load_config()
    cc = cfg["capture"]
    pw = vault.password()
    data = load_data(pw)
    use_drive = drv.available()
    drive = drv.Drive() if use_drive else None
    print(f"저장 위치: {'구글 드라이브' if use_drive else 'docs/tiles (로컬 테스트)'} / 암호화: {'켜짐' if pw else '꺼짐'}")

    # 채팅 등에서 올려둔 삭제 대기 목록(docs/data/delete_queue.json)이 있으면 먼저 처리
    q = DOCS / "data" / "delete_queue.json"
    if q.exists():
        ids = set(json.loads(q.read_text() or "[]"))
        if ids:
            print(f"🗑 삭제 대기 목록 {len(ids)}건 처리")
            delete(ids, data, drive)
            save_data(data, cfg, pw)
        q.unlink()
    if args.delete:
        delete({x.strip() for x in args.delete.split(",") if x.strip()}, data, drive)
        save_data(data, cfg, pw)
        return
    if args.analyze or args.dismiss or args.gemini:
        run_ai(args, data, cfg, drive, save=lambda: save_data(data, cfg, pw))
        save_data(data, cfg, pw)
        return

    now = dt.datetime.now(KST)
    today, stamp = now.strftime("%Y-%m-%d"), now.strftime("%Y%m%d-%H%M%S")
    marker = DOCS / "data" / "auto_last.txt"
    if args.auto and marker.exists() and marker.read_text().strip() == today:
        print(f"오늘({today}) 자동 수집은 이미 끝났어요 — 건너뜀")
        return
    only = set(args.only.split(",")) if args.only else None
    tmp = Path(tempfile.mkdtemp())

    jobs = []
    for plat, pc in cfg["platforms"].items():
        if args.platform and plat != args.platform:
            continue
        for b in pc["brands"]:
            if only and b["id"] not in only:
                continue
            if not only and b.get("active") is False:
                continue
            jobs.append({"plat": plat, "label": pc["label"], "brand": b, "cid": f"{plat}-{b['id']}-{stamp}"})
    if not jobs:
        print("수집할 브랜드가 없어요")
        sys.exit(1)

    # 1단계: 브라우저 여러 개로 동시에 캡처
    n = max(1, min(int(os.environ.get("WORKERS", cc.get("workers", 4))), len(jobs)))
    t0 = time.time()
    print(f"브랜드 {len(jobs)}개 · 브라우저 {n}개로 동시 캡처")
    chunks = [jobs[i::n] for i in range(n)]
    caps = {}
    with ProcessPoolExecutor(n) as ex:
        for part in ex.map(capture_worker, chunks, [cc] * n, [str(tmp)] * n):
            for r in part:
                caps[r["cid"]] = r
    print(f"캡처 끝 ({time.time() - t0:.0f}초)")

    # 2단계: 중복 판정 + 드라이브 업로드도 동시에
    if drive:
        for j in jobs:
            drive.folder(j["label"], drive.root)   # 플랫폼 폴더를 미리 만들어 둬서 동시 생성으로 겹치지 않게
    local = threading.local()

    def get_drive():
        if not use_drive:
            return None
        if not hasattr(local, "d"):
            local.d = drv.Drive()
        return local.d

    def finish(job):
        r = caps.get(job["cid"])
        b = job["brand"]
        if not r or r.get("error"):
            return None, f"실패: {r.get('error') if r else '캡처 결과 없음'}"
        imgs = [Image.open(fp).convert("RGB") for fp in r["files"]]
        plat, info = job["plat"], r["info"]
        prev = next((c for c in reversed(data["captures"])
                     if c["platform"] == plat and c["brand"] == b["id"] and c.get("hashes")), None)
        promo = detect_promo(info, cfg.get("promos", {}).get(plat))
        rec = {"id": job["cid"], "platform": plat, "brand": b["id"], "date": today,
               "time": now.strftime("%H:%M"), "url": b["url"], "title": info["title"],
               "promo": promo, "width": cc["width"], "height": info["height"],
               "links": info["links"], "hashes": r["hashes"], "masks": [m for m in info.get("masks", []) if m[1] < cc.get("top_px", 4000)],
               "product_bands": regions.product_bands(info["links"], info["height"], plat)}
        d = get_drive()
        same, why = unchanged(prev, rec, imgs, d, cc) if prev else (False, "첫 수집")
        rec["change"] = "변화 없음" if same else why
        reason = None if same else propose(rec, b, why)
        if reason:
            rec["ai"] = {"status": "pending", "reason": reason}
        if same:
            rec["same_as"] = prev.get("same_as") or prev["id"]
            rec["tiles"], rec["thumb"] = prev["tiles"], prev["thumb"]
            return rec, f"변화 없음 ({prev['date']}와 같음)"
        (DOCS / "thumbs").mkdir(parents=True, exist_ok=True)
        shutil.copy(r["thumb"], DOCS / "thumbs" / f"{job['cid']}.webp")
        rec["thumb"] = f"thumbs/{job['cid']}.webp"
        tiles = []
        for fp, h in zip(r["files"], r["heights"]):
            name = Path(fp).name
            if d:
                tiles.append({"drive": d.upload(fp, name, job["label"], b["name"], today[:7]), "h": h})
            else:
                dst = DOCS / "tiles" / job["cid"]
                dst.mkdir(parents=True, exist_ok=True)
                shutil.copy(fp, dst / name)
                tiles.append({"src": f"tiles/{job['cid']}/{name}", "h": h})
        rec["tiles"] = tiles
        return rec, f"{len(tiles)}조각 저장 ({why}) · 높이 {info['height']}px · 행사: {promo}"

    def safe_finish(job):
        try:
            return finish(job)
        except Exception as e:
            return None, f"실패(저장 단계): {e}"

    with ThreadPoolExecutor(6) as ex:
        outs = list(ex.map(safe_finish, jobs))

    results, failed = [], []
    for job, (rec, line) in zip(jobs, outs):
        if rec and (rec.get("ai") or {}).get("status") == "pending":
            line += " · 🧠 심층 분석 결재 올림"
            for old in data["captures"]:   # 같은 브랜드의 더 오래된 결재는 자동으로 내림
                if old["platform"] == rec["platform"] and old["brand"] == rec["brand"] and (old.get("ai") or {}).get("status") == "pending":
                    old["ai"] = {"status": "dismissed", "reason": "더 최근 캡처로 대체"}
        print(f"▶ {job['label']} / {job['brand']['name']} … {line}")
        if rec:
            data["captures"].append(rec)
            results.append(rec)
        else:
            failed.append(job["brand"]["name"])

    # 새 행사·배너 교체로 결재에 오른 캡처는 Gemini로 기본 분석까지 해둠 (무료)
    auto = [r for r in results if (r.get("ai") or {}).get("status") == "pending"]
    if auto and aimod.has_gemini() and cfg.get("ai", {}).get("auto_gemini", True):
        print(f"\n🤖 Gemini 기본 분석 {len(auto)}건")
        for rec in auto:
            files = (caps.get(rec["id"]) or {}).get("files") or []
            imgs = [Image.open(fp).convert("RGB") for fp in files]
            try:
                print(f"  {gemini_one(rec, imgs, cfg) if imgs else '⚠ 이미지 없음'}: {rec['brand']}", flush=True)
            except aimod.QuotaExhausted as e:   # 분석이 막혀도 수집 기록은 꼭 저장
                print(f"  ⛔ {e} — 기본 분석은 여기까지, 남은 건은 결재함 버튼으로 나중에", flush=True)
                break

    n = prune_unchanged(data, cc.get("unchanged_keep_days", 7))
    if n:
        print(f"🧹 {cc.get('unchanged_keep_days', 7)}일 지난 '변화 없음' 기록 {n}건 정리")
    save_data(data, cfg, pw)
    if args.auto and results:
        marker.write_text(today)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n완료: {len(results)}개 수집, 실패 {len(failed)}개 {failed if failed else ''} · 전체 {time.time() - t0:.0f}초")
    if not results:
        sys.exit(1)


def propose(rec: dict, brand: dict, why: str) -> str | None:
    """모든 캡처를 분석하지 않고, 볼 만한 것만 결재함에 올린다."""
    promo = rec["promo"]
    if brand.get("fav") and why in ("첫 수집", "상단 배너 바뀜", "행사 분류 바뀜"):
        return f"즐겨찾기 브랜드 · {why}" + (f" ({promo})" if promo != "상시" else "")
    if why == "행사 분류 바뀜" and promo != "상시":
        return f"새 행사 시작: {promo}"
    return None


def ai_meta(c: dict, cfg: dict) -> dict:
    names = {(k, b["id"]): b["name"] for k, p in cfg["platforms"].items() for b in p["brands"]}
    return {"brand": names.get((c["platform"], c["brand"]), c["brand"]),
            "platform": cfg["platforms"][c["platform"]]["label"], "date": c["date"], "title": c.get("title", ""),
            "bands": c.get("product_bands") or regions.product_bands(c.get("links", []), c["height"], c["platform"])}


def push_progress(note: str) -> None:
    """분석 도중 결과를 GitHub에 올려 뷰어에서 바로 보이게 (Actions에서만)."""
    if not os.environ.get("PUSH_PROGRESS"):
        return
    import subprocess
    cmds = [["git", "add", "-A", "docs"],
            ["git", "-c", "user.name=promo-collector-bot", "-c", "user.email=actions@users.noreply.github.com",
             "commit", "-q", "-m", f"🤖 AI 분석 진행 {note}"],
            ["git", "pull", "-q", "--rebase", "-X", "theirs", "origin", "main"],
            ["git", "push", "-q"]]
    for c in cmds:
        if subprocess.run(c, cwd=ROOT, capture_output=True).returncode != 0 and c[1] != "commit":
            print(f"    (중간 업로드 실패: {' '.join(c[:2])})", flush=True)
            return
    print(f"    ⬆ 중간 결과 올림 ({note})", flush=True)


def gemini_one(c: dict, imgs: list[Image.Image], cfg: dict) -> str:
    """Gemini 기본 분석 1건. 결과는 c['gem']에 저장. 한도 소진이면 QuotaExhausted를 그대로 던짐."""
    try:
        out = aimod.basic(imgs, ai_meta(c, cfg), cfg, ROOT)
        c["gem"] = {"status": "done", "at": dt.datetime.now(KST).isoformat(timespec="minutes"), **out}
        return "🤖 Gemini 기본 분석 완료"
    except aimod.QuotaExhausted:
        raise
    except Exception as e:
        c["gem"] = {"status": "error", "error": (str(e).splitlines() or ["오류"])[0][:200]}
        return f"⚠ Gemini 분석 실패: {c['gem']['error']}"


def run_ai(args, data: dict, cfg: dict, drive, save=None) -> None:
    ids = lambda v: [x.strip() for x in (v or "").split(",") if x.strip()]
    by_id = {c["id"]: c for c in data["captures"]}
    label = lambda c: f"{ai_meta(c, cfg)['brand']} {c['date']} {c['time']}"
    for cid in ids(args.dismiss):
        if cid in by_id:
            by_id[cid]["ai"] = {**(by_id[cid].get("ai") or {}), "status": "dismissed", "reason": "반려"}
            print(f"✋ 심층 분석 반려: {cid}")
    top = cfg.get("ai", {}).get("top_px", 0)

    # Gemini 기본 분석 (무료) — 여러 건이면 5건마다 중간 결과를 올림
    gl = [c for c in ids(args.gemini) if c in by_id]
    if gl and not aimod.has_gemini():
        print("⚠ GEMINI_API_KEY가 없어서 기본 분석을 못 했어요")
        for cid in gl:
            by_id[cid]["gem"] = {"status": "error", "error": "GEMINI_API_KEY 없음"}
        gl = []
    if len(gl) > 1:
        print(f"🤖 Gemini 기본 분석 {len(gl)}건 시작", flush=True)
    for n, cid in enumerate(gl, 1):
        c = by_id[cid]
        imgs = load_tiles(c, drive, top)
        try:
            line = gemini_one(c, imgs, cfg) if imgs else "⚠ 캡처 이미지를 불러오지 못함"
        except aimod.QuotaExhausted as e:
            print(f"⛔ {e} — {n - 1}/{len(gl)}건까지 하고 멈춤. 남은 건은 다시 버튼을 누르면 이어서 해요", flush=True)
            break
        print(f"[{n}/{len(gl)}] {line}: {label(c)}", flush=True)
        if n < len(gl):
            time.sleep(cfg.get("ai", {}).get("gemini_gap", 35))   # 무료 등급 분당 한도 때문에 간격을 둠
        if save and len(gl) > 1 and n % 5 == 0 and n < len(gl):
            save()
            push_progress(f"{n}/{len(gl)}")

    # Claude 심층 분석 (유료)
    todo = [by_id[c] for c in ids(args.analyze) if c in by_id]
    if not todo:
        return
    if not aimod.has_claude():
        print("⚠ ANTHROPIC_API_KEY가 없어서 심층 분석을 못 했어요")
        for c in todo:
            c["ai"] = {**(c.get("ai") or {}), "status": "error", "error": "ANTHROPIC_API_KEY 없음"}
        return
    tin = tout = 0
    for c in todo:
        try:
            imgs = load_tiles(c, drive, top)
            if not imgs:
                raise RuntimeError("캡처 이미지를 불러오지 못함")
            g = c.get("gem") or {}
            out = aimod.deep(imgs, ai_meta(c, cfg), cfg, ROOT, g.get("result") if g.get("status") == "done" else None)
            c["ai"] = {**(c.get("ai") or {}), "status": "done", "at": dt.datetime.now(KST).isoformat(timespec="minutes"), **out}
            tin += out["tokens"]["in"]; tout += out["tokens"]["out"]
            print(f"🧠 Claude 심층 분석 완료: {label(c)} (토큰 {out['tokens']['in']}+{out['tokens']['out']})")
        except Exception as e:
            msg = (str(e).splitlines() or ["오류"])[0]
            if "credit balance" in msg.lower():
                msg = "Anthropic 크레딧이 없어요 — Claude Console에서 충전한 뒤 다시 요청하세요"
            c["ai"] = {**(c.get("ai") or {}), "status": "error", "error": msg[:200]}
            print(f"⚠ 심층 분석 실패: {label(c)} — {c['ai']['error']}")
    print(f"Claude 사용 토큰 합계: 입력 {tin} · 출력 {tout}")


def capture_worker(jobs: list[dict], cc: dict, tmpdir: str) -> list[dict]:
    """따로 뜬 프로세스에서 브라우저 하나로 맡은 브랜드들을 차례로 캡처해 파일로 저장."""
    out = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            viewport={"width": cc["width"], "height": 900}, locale="ja-JP", timezone_id="Asia/Tokyo",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
        for job in jobs:
            cid = job["cid"]
            page = ctx.new_page()
            try:
                info, imgs = capture(page, job["brand"]["url"], cc)
                if not imgs:
                    raise RuntimeError("캡처된 화면 없음")
                files = []
                for i, im in enumerate(imgs):
                    fp = Path(tmpdir) / f"{cid}_{i:02d}.webp"
                    im.save(fp, "WEBP", quality=cc["webp_quality"])
                    files.append(str(fp))
                thumb = imgs[0].crop((0, 0, cc["width"], min(imgs[0].height, 900)))
                thumb.thumbnail((360, 360))
                tp = Path(tmpdir) / f"{cid}_thumb.webp"
                thumb.save(tp, "WEBP", quality=70)
                out.append({"cid": cid, "info": info, "files": files, "heights": [im.height for im in imgs],
                            "hashes": [dhash(im) for im in apply_masks(imgs, info.get("masks"), HEADER_PX.get(job["plat"], 0))],
                            "thumb": str(tp)})
            except Exception as e:
                out.append({"cid": cid, "error": (str(e).splitlines() or ["알 수 없는 오류"])[0][:200]})
            finally:
                page.close()
        browser.close()
    return out


if __name__ == "__main__":
    main()
