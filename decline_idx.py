"""국토교통부 쇠퇴진단 '지표값'(Idx) API — 등급(1~10)이 아니라 실제 측정값(%, 비율)을 제공.
DceDgnssGradeService(등급)의 형제 서비스. 시군구 조회(getIdxSigngu).
엔드포인트가 배포본마다 다를 수 있어 두 후보를 순차 시도하고, 실패 시 빈 dict 반환 -> app.py에서 등급기반 판정으로 안전 폴백.
유효 base 확정 후 나머지 지표코드는 병렬(ThreadPool) 조회해 신규 시군구 첫 조회 지연 최소화."""
import requests, config
from concurrent.futures import ThreadPoolExecutor

BASES = [
    "https://apis.data.go.kr/1611000/DceDgnssIdxService",
    "https://apis.data.go.kr/1613574/DceDgnssIdxService",
]

def _num(v):
    try:
        return float(str(v).replace("%", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None

def _body(base, idx_cd, signgu_cd, year):
    """단일 지표코드 조회(재시도 없이 짧은 타임아웃). 실패 시 None."""
    try:
        r = requests.get(f"{base}/getIdxSigngu", params={
            "serviceKey": config.SBIZ_SERVICE_KEY, "signguCd": signgu_cd,
            "idxCd": idx_cd, "year": year, "type": "json",
            "numOfRows": 3, "pageNo": 1}, timeout=8)
        j = r.json()
        return j.get("body") or (j.get("response", {}) or {}).get("body")
    except Exception:
        return None

def _mk(b):
    if not b:
        return None
    name = b.get("idxMean") or b.get("gradeMean") or b.get("idxNm") or ""
    val = _num(b.get("value"))
    if name and val is not None:
        return {"name": str(name).replace(" 지표", "").replace(" 등급", ""),
                "value": val, "unit": b.get("unit") or b.get("valueUnit") or ""}
    return None

def _norm(s):
    """정부 표기 률/율 혼용 정규화. find_value와 반드시 같은 규칙을 써야 한다."""
    return (s or "").replace("률", "율")

# --- 호출 수 축소용 학습 캐시 -------------------------------------------------
# data.go.kr은 계정당 동시요청 스로틀링이라 개선 여지가 '호출 수 축소'뿐이다(의사결정 F-4).
# 지표코드(VALUE0000n) ↔ 지표명 대응은 전국 공통이므로, 첫 전체 스캔에서 한 번 배워두면
# 이후 시군구는 실제로 쓰는 3개만 호출하면 된다(40회 → 3회).
# 학습분으로 필요한 지표를 못 채우면 전체 스캔으로 자동 폴백하므로,
# 최악의 경우도 '지금과 같은 속도'일 뿐 결과가 틀어지지는 않는다.
_BASE_OK = None      # 유효 base URL(배포본마다 다름) 1회 판별 후 재사용
_NAME2CODE = {}      # 정규화 지표명 -> VALUE 코드

def _pick_base(signgu_cd, year):
    global _BASE_OK
    if _BASE_OK:
        return _BASE_OK
    for base in BASES:
        b = _body(base, "VALUE00001", signgu_cd, year)
        if b and (b.get("idxMean") or b.get("gradeMean") or b.get("value") is not None):
            _BASE_OK = base
            return base
    return None

def _fetch(base, codes, signgu_cd, year):
    """지정한 코드만 병렬 조회 → [{name, value, unit}]. 조회하면서 코드↔지표명을 학습한다."""
    if not codes:
        return []
    with ThreadPoolExecutor(max_workers=min(10, len(codes))) as ex:
        bodies = list(ex.map(lambda c: _body(base, c, signgu_cd, year), codes))
    out = []
    for code, b in zip(codes, bodies):
        r = _mk(b)
        if r:
            _NAME2CODE[_norm(r["name"])] = code
            out.append(r)
    return out

def _codes_for(wanted):
    """wanted(키 묶음들)를 학습된 코드로 해석. 하나라도 못 찾으면 None(→ 전체 스캔)."""
    codes = []
    for keys in wanted:
        hit = None
        for k in keys:
            nk = _norm(k)
            for name, code in _NAME2CODE.items():
                if nk in name:
                    hit = code
                    break
            if hit:
                break
        if not hit:
            return None
        if hit not in codes:
            codes.append(hit)
    return codes

def _covers(values, wanted):
    """축소 조회 결과가 필요한 지표를 전부 담았는지 검증(find_value와 같은 매칭 규칙)."""
    return all(find_value(values, *keys)[0] is not None for keys in wanted)

def sigungu_values(signgu_cd, year="2016", max_codes=40, wanted=None):
    """VALUE00001~40 실측값 수집 → [{name, value, unit}].

    wanted를 주면 학습된 코드만 골라 호출하고, 필요한 지표를 다 못 채우면
    전체 스캔으로 자동 폴백한 뒤 그 결과로 다시 학습한다."""
    base = _pick_base(signgu_cd, year)
    if not base:
        return []
    if wanted:
        codes = _codes_for(wanted)
        if codes:
            narrow = _fetch(base, codes, signgu_cd, year)
            if _covers(narrow, wanted):
                return narrow
            # 학습분이 이 시군구엔 안 맞음 → 전체 스캔으로 폴백
    return _fetch(base, [f"VALUE{n:05d}" for n in range(1, max_codes + 1)], signgu_cd, year)

def find_value(values, *keys):
    """정부 표기 률/율 혼용 정규화 후 매칭."""
    for k in keys:
        nk = _norm(k)
        for v in values:
            if nk in _norm(v.get("name")):
                return v.get("value"), v.get("name"), v.get("unit")
    return None, None, None
