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
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DAILY = DATA / "daily"          # 날짜별 원본: daily/20261211.json
STOCKS = DATA / "stocks"        # 종목별 차트용
THEMES = ROOT / "config" / "themes.json"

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
    themes = json.loads(THEMES.read_text("utf-8")) if THEMES.exists() else {}
    code_themes = {}
    for theme, codes in themes.items():
        for c in codes:
            code_themes.setdefault(c, []).append(theme)

    STOCKS.mkdir(parents=True, exist_ok=True)
    rows = []
    for code in days[-1][1]:                    # 마지막 날 거래된 종목만
        series = [(d, day[code]) for d, day in days if code in day]
        ind = indicators(series)
        ind["code"] = code
        ind["themes"] = code_themes.get(code, [])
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
    return latest


if __name__ == "__main__":
    key = os.environ.get("SERVICE_KEY")
    if not key:
        sys.exit("SERVICE_KEY 환경변수가 없습니다.")
    added = update_history(key)
    print("새로 받은 날짜:", added or "없음")
    latest = build()
    print(f"기준일 {latest['base_date']} · {latest['count']}종목 저장")
