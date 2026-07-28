"""KOSIS(통계청 국가통계포털) 공유서비스 API 연동.
시군구별 연도별 실측 시계열(인구/사업체 등)을 조회해 그래프용 데이터로 반환한다.
- 인구: 주민등록인구 DT_1B040A3(orgId 101), itmId=T20(총인구수), objL1=시군구코드, prdSe=Y
- KOSIS 시군구 코드는 우리 앱의 법정동 앞5자리(_signgu_from_geo)와 일치(예: 기장군 26710).
KOSIS API는 해외/컨테이너에서도 접속 가능(data.go.kr과 달리)."""
import os, json
import urllib.request, urllib.parse

KOSIS_KEY = os.environ.get("KOSIS_KEY", "")
_BASE = "https://kosis.kr/openapi/Param/statisticsParameterData.do"
_TIMEOUT = 8
_CACHE = {}   # (kind, code) -> series list


def _get(params):
    q = urllib.parse.urlencode(params)
    url = _BASE + "?" + q
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        raw = r.read().decode("utf-8", "replace")
    data = json.loads(raw)
    if isinstance(data, dict):  # {"err":..,"errMsg":..}
        return None
    return data


def _series(kind, org, tbl, itm, code, sy, ey):
    """단일 시군구·연도구간 시계열 → [{"year":int,"value":float}] (연도 오름차순)."""
    ck = (kind, code, sy, ey)
    if ck in _CACHE:
        return _CACHE[ck]
    if not KOSIS_KEY or not code:
        return []
    params = {
        "method": "getList", "apiKey": KOSIS_KEY,
        "orgId": org, "tblId": tbl, "itmId": itm, "objL1": code,
        "prdSe": "Y", "startPrdDe": str(sy), "endPrdDe": str(ey),
        "format": "json", "jsonVD": "Y",
    }
    try:
        rows = _get(params)
    except Exception:
        rows = None
    out = []
    if rows:
        for r in rows:
            try:
                y = int(str(r.get("PRD_DE"))[:4])
                v = float(r.get("DT"))
                out.append({"year": y, "value": v})
            except (TypeError, ValueError):
                continue
    out.sort(key=lambda x: x["year"])
    # 중복 연도 제거(마지막 값 유지)
    dedup = {}
    for p in out:
        dedup[p["year"]] = p["value"]
    out = [{"year": y, "value": dedup[y]} for y in sorted(dedup)]
    _CACHE[ck] = out
    return out


def population_series(sigungu_code, start_year=2014, end_year=2023):
    """시군구 총인구수(주민등록) 연도별 실측 시계열."""
    code = str(sigungu_code)[:5] if sigungu_code else None
    return _series("pop", "101", "DT_1B040A3", "T20", code, start_year, end_year)


def trends(sigungu_code, start_year=2014, end_year=2023):
    """대상 시군구의 그래프용 시계열 묶음. 확보된 지표만 채운다."""
    pop = population_series(sigungu_code, start_year, end_year)
    return {
        "population": pop,
        "business": [],      # 전국사업체조사(시도 분리) 연동 예정
        "old_building": [],  # 노후주택/건축물 연동 예정
    }


# --- 법정 인구 쇠퇴 판정 ---------------------------------------------------
# 「도시재생 활성화 및 지원에 관한 특별법 시행령」 제17조 인구 기준:
#   ① 최근 30년간 가장 많았던 시기의 인구 대비 20% 이상 감소, 또는
#   ② 최근 5년간 3년 연속 감소
# 둘 중 하나면 충족.
# 그동안은 단일 기간 변화율만 있어 "감소 추세" 신호로만 표시했는데(의사결정 F-3),
# KOSIS 주민등록인구(DT_1B040A3)가 1992년부터 제공되는 것을 실측 확인해 ①을 직접 계산할 수 있게 됐다.
LEGAL_POP_DROP_PCT = 20.0
LEGAL_SPAN_YEARS = 30
LEGAL_MIN_SAMPLE = 10      # 이보다 짧으면 법정 판정을 하지 않는다(억지 판정 금지)

def population_legal(sigungu_code, end_year=2023, span=LEGAL_SPAN_YEARS):
    """인구 기준 법정 판정. 시계열이 부족하면 None → 호출부가 기존 '감소 추세' 표기로 폴백."""
    try:
        series = population_series(sigungu_code, int(end_year) - span + 1, int(end_year))
    except (TypeError, ValueError):
        return None
    if len(series) < LEGAL_MIN_SAMPLE:
        return None
    peak = max(series, key=lambda p: p["value"])
    last = series[-1]
    drop_pct = ((peak["value"] - last["value"]) / peak["value"] * 100.0) if peak["value"] else 0.0

    # ② 최근 5년간 3년 연속 감소.
    # 최근 5개 연도값(= 전년 대비 변화 4회) 안에서 연속 감소 구간의 최대 길이를 본다.
    # 6개 값(변화 5회)으로 잡으면 "최근 6년"이 되어 법정보다 느슨해진다 —
    # 쇠퇴 판정을 과하게 내리는 방향이므로 좁은 쪽을 택한다.
    tail = series[-5:]
    run = best = 0
    for a, b in zip(tail, tail[1:]):
        run = run + 1 if b["value"] < a["value"] else 0
        best = max(best, run)

    by_drop = drop_pct >= LEGAL_POP_DROP_PCT
    by_run = best >= 3
    return {
        "years": f'{series[0]["year"]}~{last["year"]}',
        "span_used": len(series),
        "peak_year": peak["year"], "peak_value": peak["value"],
        "last_year": last["year"], "last_value": last["value"],
        "drop_pct": round(drop_pct, 1),
        "consecutive_decline": best,
        "met_by_drop": by_drop, "met_by_run": by_run,
        "met": by_drop or by_run,
    }
