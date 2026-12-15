"""
마이스톡노트 데이터 수집기
- 금융위원회_주식시세정보 API에서 전 종목(코스피·코스닥) 일별 시세를 받아
- 최근 70거래일을 쌓아 두고, 검색기용 지표를 계산해
- data/latest.json (검색기용, 가벼운 파일)
- data/stocks/<종목코드>.json (차트용, 종목을 눌렀을 때만 읽음)
  을 만든다.

실행: SERVICE_KEY=발급키 python scripts/collect.py
외부 라이브러리 없이 파이썬 기본 기능만 사용한다.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DAILY = DATA / "daily"          # 날짜별 원본: daily/20261211.json
STOCKS = DATA / "stocks"        # 종목별 차트용
THEMES = ROOT / "config" / "themes.json"               # 테마 수동 보정(추가·제외)
THEME_KEYWORDS = ROOT / "config" / "theme_keywords.json"  # 테마 자동 분류 키워드
LISTING = ROOT / "config" / "listing.json"             # 상장법인 업종·주요제품 (주 1회 자동 갱신)
KIND_URL = "https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13"

API = "https://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo"
KEEP_DAYS = 70      # 보관할 거래일 수 (20일 평균 + 여유)
CHART_DAYS = 60     # 차트에 보여줄 거래일 수
MARKETS = {"KOSPI", "KOSDAQ"}
KST = timezone(timedelta(hours=9))


# ---------------------------------------------------------------- 수집
def fetch_day(service_key, bas_dt, rows=1000):
    """하루치 전 종목 시세. 휴장일이면 빈 리스트."""
    out, page = [], 1
    while True:
        q = urllib.parse.urlencode({
            "serviceKey": service_key, "resultType": "json",
            "basDt": bas_dt, "numOfRows": rows, "pageNo": page,
        }, safe="%")
        for attempt in range(3):
            try:
                with urllib.request.urlopen(f"{API}?{q}", timeout=30) as r:
                    body = json.loads(r.read().decode("utf-8"))
                break
            except Exception as e:  # 일시 오류는 3번까지 재시도
                if attempt == 2:
                    raise RuntimeError(f"{bas_dt} 수집 실패: {e}")
                time.sleep(3)
        b = body["response"]["body"]
        items = (b.get("items") or {}).get("item") or []
        if isinstance(items, dict):
            items = [items]
        out += items
        if page * rows >= int(b.get("totalCount", 0)):
            return out
        page += 1


def compact(items):
    """필요한 값만 남겨 용량을 줄인다. {코드: [이름, 시장, 종가, 등락률, 거래량, 거래대금, 시총, 고가]}"""
    day = {}
    for it in items:
        if it.get("mrktCtg") not in MARKETS:
            continue
        day[it["srtnCd"]] = [
            it["itmsNm"], it["mrktCtg"], int(it["clpr"]), float(it["fltRt"]),
            int(it["trqu"]), int(it["trPrc"]), int(it["mrktTotAmt"]), int(it["hipr"]),
        ]
    return day


def update_history(service_key, today=None):
    """아직 없는 최근 거래일을 채운다. 첫 실행이면 약 100일을 거슬러 받는다."""
    DAILY.mkdir(parents=True, exist_ok=True)
    have = {p.stem for p in DAILY.glob("*.json")}
    today = today or datetime.now(KST).date()
    lookback = 7 if have else 100
    added = []
    for i in range(lookback, 0, -1):          # 오늘 데이터는 다음 날 올라오므로 어제까지
        d = (today - timedelta(days=i))
        if d.weekday() >= 5:
            continue
        key = d.strftime("%Y%m%d")
        if key in have:
            continue
        day = compact(fetch_day(service_key, key))
        if day:                                # 빈 날 = 휴장일 또는 아직 미공개
            (DAILY / f"{key}.json").write_text(json.dumps(day, ensure_ascii=False, separators=(",", ":")), "utf-8")
            added.append(key)
    for p in sorted(DAILY.glob("*.json"))[:-KEEP_DAYS]:   # 오래된 날짜 정리
        p.unlink()
    return added


# ---------------------------------------------------------------- 업종·테마
class _Table(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell, self.in_cell = [], None, "", False
    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.in_cell, self.cell = True, ""
    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.row is not None:
            self.row.append(self.cell.strip())
            self.in_cell = False
        elif tag == "tr" and self.row:
            self.rows.append(self.row)
            self.row = None
    def handle_data(self, data):
        if self.in_cell:
            self.cell += data


def refresh_listing(max_age_days=7):
    """KRX 상장법인목록(업종·주요제품)을 주 1회 내려받는다. 실패하면 기존 파일을 그대로 쓴다."""
    today = datetime.now(KST).date()
    if LISTING.exists():                    # 파일 안에 적힌 갱신일 기준 (GitHub에서는 파일 시각이 매번 바뀜)
        updated = json.loads(LISTING.read_text("utf-8")).get("updated", "2000-01-01")
        if (today - datetime.strptime(updated, "%Y-%m-%d").date()).days < max_age_days:
            return "최신"
    try:
        req = urllib.request.Request(KIND_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            html = r.read().decode("euc-kr", errors="replace")
        p = _Table()
        p.feed(html)
        head, rows = p.rows[0], p.rows[1:]
        i = {k: head.index(k) for k in ("시장구분", "종목코드", "업종", "주요제품")}
        listing = {r[i["종목코드"]]: [r[i["업종"]], r[i["주요제품"]]]
                   for r in rows if len(r) == len(head) and r[i["시장구분"]] in ("유가", "코스닥")}
        if len(listing) < 1500:              # 비정상 응답이면 덮어쓰지 않음
            return f"갱신 실패(행 수 {len(listing)})"
        LISTING.parent.mkdir(parents=True, exist_ok=True)
        data = {"updated": today.isoformat(), "stocks": listing}
        LISTING.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
        return f"갱신 {len(listing)}종목"
    except Exception as e:
        return f"갱신 실패({e}) — 기존 분류 사용"


def classify(listing):
    """종목코드 → 테마 목록. 키워드 자동 분류 후 config/themes.json의 add/remove로 보정."""
    keywords = json.loads(THEME_KEYWORDS.read_text("utf-8")) if THEME_KEYWORDS.exists() else {}
    manual = json.loads(THEMES.read_text("utf-8")) if THEMES.exists() else {}
    result = {}
    for theme, words in keywords.items():
        for code, (sector, products) in listing.items():
            text = f"{sector} {products}"
            if any(w in text for w in words):
                result.setdefault(code, []).append(theme)
    for theme, rule in manual.items():
        if isinstance(rule, list):           # 예전 형식 {"테마": [코드...]} 도 허용
            rule = {"add": rule}
        for code in rule.get("add", []):
            if theme not in result.setdefault(code, []):
                result[code].append(theme)
        for code in rule.get("remove", []):
            if theme in result.get(code, []):
                result[code].remove(theme)
    return result


# ---------------------------------------------------------------- 지표
def streak(values, cond):
    n = 0
    for v in reversed(values):
        if not cond(v):
            break
        n += 1
    return n


def indicators(series):
    """series: 날짜순 [(날짜, row)] 한 종목. 마지막 날 기준 지표를 돌려준다."""
    closes = [r[2] for _, r in series]
    chgs = [r[3] for _, r in series]
    vols = [r[4] for _, r in series]
    last = series[-1][1]
    prev20_v = vols[-21:-1]
    prev20_c = closes[-21:-1]
    avg = lambda xs: sum(xs) / len(xs) if xs else 0
    v_avg = avg(prev20_v)
    ma5, ma20 = avg(closes[-5:]), avg(closes[-20:])
    hi20 = max(closes[-20:])
    up = streak(chgs, lambda c: c > 0)
    down_before = streak(chgs[:-1], lambda c: c < 0) if chgs[-1] > 0 else 0
    return {
        "name": last[0], "market": last[1],
        "close": closes[-1], "chg": round(chgs[-1], 2),
        "vol": vols[-1],
        "value": round(last[5] / 1e8, 1),          # 거래대금(억원)
        "mcap": round(last[6] / 1e8),              # 시가총액(억원)
        "vol_ratio20": round(vols[-1] / v_avg, 2) if v_avg else None,
        "up_streak": up,
        "down_streak": streak(chgs, lambda c: c < 0),
        "rebound": down_before >= 3,               # 3일 이상 내리다 오늘 반등
        "upper_limit": chgs[-1] >= 29.5,
        "high20_new": len(prev20_c) == 20 and closes[-1] > max(prev20_c),
        "near_high20": round((closes[-1] / hi20 - 1) * 100, 2),
        "ma5_gap": round((closes[-1] / ma5 - 1) * 100, 2),
        "ma20_gap": round((closes[-1] / ma20 - 1) * 100, 2),
        "days": len(series),                       # 신규 상장 등 데이터가 짧은 종목 표시용
    }


def build():
    files = sorted(DAILY.glob("*.json"))
    if not files:
        sys.exit("수집된 데이터가 없습니다.")
    days = [(p.stem, json.loads(p.read_text("utf-8"))) for p in files]
    base = days[-1][0]
    listing = json.loads(LISTING.read_text("utf-8"))["stocks"] if LISTING.exists() else {}
    code_themes = classify(listing)

    STOCKS.mkdir(parents=True, exist_ok=True)
    rows, by_sector, by_theme = [], {}, {}
    for code in days[-1][1]:                    # 마지막 날 거래된 종목만
        series = [(d, day[code]) for d, day in days if code in day]
        ind = indicators(series)
        ind["code"] = code
        ind["sector"] = listing.get(code, ["기타", ""])[0]
        ind["themes"] = code_themes.get(code, [])
        by_sector.setdefault(ind["sector"], []).append(code)
        for t in ind["themes"]:
            by_theme.setdefault(t, []).append(code)
        rows.append(ind)
        chart = [[d, r[2], r[4]] for d, r in series[-CHART_DAYS:]]
        (STOCKS / f"{code}.json").write_text(json.dumps(chart, separators=(",", ":")), "utf-8")

    rows.sort(key=lambda r: -r["mcap"])
    latest = {
        "base_date": f"{base[:4]}-{base[4:6]}-{base[6:]}",
        "generated_at": datetime.now(KST).isoformat(timespec="minutes"),
        "source": "금융위원회_주식시세정보(공공데이터포털)",
        "count": len(rows),
        "stocks": rows,
    }
    (DATA / "latest.json").write_text(json.dumps(latest, ensure_ascii=False, separators=(",", ":")), "utf-8")
    # 산업·테마별 종목 목록 (산업별 페이지용). 시가총액 큰 순서.
    order = {r["code"]: i for i, r in enumerate(rows)}
    for name, groups in (("sectors.json", by_sector), ("themes.json", by_theme)):
        out = {k: sorted(v, key=order.get) for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))}
        (DATA / name).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), "utf-8")
    return latest


if __name__ == "__main__":
    key = os.environ.get("SERVICE_KEY")
    if not key:
        sys.exit("SERVICE_KEY 환경변수가 없습니다.")
    print("업종 목록:", refresh_listing())
    added = update_history(key)
    print("새로 받은 날짜:", added or "없음")
    latest = build()
    print(f"기준일 {latest['base_date']} · {latest['count']}종목 저장")
