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
from pathlib import Path

import yaml
from PIL import Image
from playwright.sync_api import sync_playwright

from src import drive as drv
from src import vault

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
      if (r.top > window.innerHeight / 2 || r.height > window.innerHeight * 0.8) {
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
  return {
    height: Math.round(H),
    title: document.title,
    text: (document.body.innerText || '').slice(0, 4000),
    alts: alts.join(' ').slice(0, 4000),
    links,
  };
}
"""


def load_config():
    return yaml.safe_load(Path(os.environ.get("CONFIG", ROOT / "config.yaml")).read_text(encoding="utf-8"))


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


def similar(h1: list[int], h2: list[int], ratio: float) -> bool:
    if not h1 or not h2 or abs(len(h1) - len(h2)) > 1:
        return False
    same = sum(1 for a, b in zip(h1, h2) if bin(a ^ b).count("1") <= 12)
    return same / max(len(h1), len(h2)) >= ratio


def capture(page, url, cc):
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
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
        page.wait_for_load_state("networkidle", timeout=10000)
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="브랜드 id (쉼표로 여러 개)")
    ap.add_argument("--platform", help="qoo10 / rakuten")
    args = ap.parse_args()

    cfg = load_config()
    cc = cfg["capture"]
    pw = vault.password()
    data = load_data(pw)
    use_drive = drv.available()
    drive = drv.Drive() if use_drive else None
    print(f"저장 위치: {'구글 드라이브' if use_drive else 'docs/tiles (로컬 테스트)'} / 암호화: {'켜짐' if pw else '꺼짐'}")

    now = dt.datetime.now(KST)
    today, stamp = now.strftime("%Y-%m-%d"), now.strftime("%Y%m%d-%H%M")
    only = set(args.only.split(",")) if args.only else None
    tmp = Path(tempfile.mkdtemp())
    results, failed = [], []

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            viewport={"width": cc["width"], "height": 900}, locale="ja-JP", timezone_id="Asia/Tokyo",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
        for plat, pc in cfg["platforms"].items():
            if args.platform and plat != args.platform:
                continue
            for b in pc["brands"]:
                if only and b["id"] not in only:
                    continue
                cid = f"{plat}-{b['id']}-{stamp}"
                print(f"▶ {pc['label']} / {b['name']} … ", end="", flush=True)
                page = ctx.new_page()
                try:
                    info, imgs = capture(page, b["url"], cc)
                except Exception as e:
                    print(f"실패: {e}")
                    failed.append(b["name"])
                    page.close()
                    continue
                page.close()
                if not imgs:
                    print("캡처된 화면 없음")
                    failed.append(b["name"])
                    continue

                hashes = [dhash(im) for im in imgs]
                prev = next((c for c in reversed(data["captures"])
                             if c["platform"] == plat and c["brand"] == b["id"] and c.get("hashes")), None)
                promo = detect_promo(info, cfg.get("promos", {}).get(plat))
                rec = {"id": cid, "platform": plat, "brand": b["id"], "date": today,
                       "time": now.strftime("%H:%M"), "url": b["url"], "title": info["title"],
                       "promo": promo, "width": cc["width"], "height": info["height"],
                       "links": info["links"], "hashes": hashes}

                # 썸네일(뷰어 목록용, 저장소에 보관)
                thumb = imgs[0].crop((0, 0, cc["width"], min(imgs[0].height, 900)))
                thumb.thumbnail((360, 360))
                (DOCS / "thumbs").mkdir(parents=True, exist_ok=True)

                if prev and similar(prev["hashes"], hashes, cc["unchanged_ratio"]):
                    rec["same_as"] = prev.get("same_as") or prev["id"]
                    rec["tiles"] = prev["tiles"]
                    rec["thumb"] = prev["thumb"]
                    print(f"변화 없음 ({prev['date']}와 같음)")
                else:
                    thumb.save(DOCS / "thumbs" / f"{cid}.webp", "WEBP", quality=70)
                    rec["thumb"] = f"thumbs/{cid}.webp"
                    tiles = []
                    for i, im in enumerate(imgs):
                        fp = tmp / f"{cid}_{i:02d}.webp"
                        im.save(fp, "WEBP", quality=cc["webp_quality"])
                        if drive:
                            fid = drive.upload(str(fp), fp.name, pc["label"], b["name"], today[:7])
                            tiles.append({"drive": fid, "h": im.height})
                        else:
                            dst = DOCS / "tiles" / cid
                            dst.mkdir(parents=True, exist_ok=True)
                            shutil.copy(fp, dst / fp.name)
                            tiles.append({"src": f"tiles/{cid}/{fp.name}", "h": im.height})
                    rec["tiles"] = tiles
                    print(f"{len(tiles)}조각 저장 · 높이 {info['height']}px · 행사: {promo}")
                data["captures"].append(rec)
                results.append(rec)
        browser.close()

    save_data(data, cfg, pw)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n완료: {len(results)}개 수집, 실패 {len(failed)}개 {failed if failed else ''}")
    if not results:
        sys.exit(1)


if __name__ == "__main__":
    main()
