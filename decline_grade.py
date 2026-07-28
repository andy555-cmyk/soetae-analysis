"""국토교통부 쇠퇴진단 등급 API (data.go.kr 15058591, 1611000/DceDgnssGradeService).
인구사회·산업경제·물리환경 3부문 개별지표를 등급값(1~10)으로 제공. 계정 공용 인증키 사용.
시군구 조회(getGradeSigngu) 검증 완료. 신규 시군구 첫 조회 지연을 줄이기 위해 병렬(ThreadPool) 조회."""
import requests, config
from concurrent.futures import ThreadPoolExecutor

BASE = "https://apis.data.go.kr/1611000/DceDgnssGradeService"

SECTOR = {}
for n in list(range(1,17))+[25]: SECTOR[f"GRADE{n:05d}"]="인구사회"
for n in [17,18,19,20,21,22,23,24,26,27,28,29,30,31,32]: SECTOR[f"GRADE{n:05d}"]="산업경제"
for n in [33,34,35,36,37,38,39,40]: SECTOR[f"GRADE{n:05d}"]="물리환경"

def _num(v):
    try: return float(v)
    except: return None

def _get_body(gc, signgu_cd, year):
    """단일 등급코드 조회(재시도 없이 짧은 타임아웃). 실패 시 None."""
    try:
        return requests.get(f"{BASE}/getGradeSigngu", params={
            "serviceKey":config.SBIZ_SERVICE_KEY,"signguCd":signgu_cd,
            "gradeCd":gc,"year":year,"type":"json","numOfRows":3,"pageNo":1},
            timeout=8).json().get("body")
    except Exception:
        return None

def _norm(s):
    """정부 표기 률/율 혼용 정규화. app._find_grade와 반드시 같은 규칙을 써야 한다."""
    return (s or "").replace("률", "율")

# 등급코드(GRADE0000n) ↔ 지표명 대응은 전국 공통이므로 첫 전체 스캔에서 학습해 두고,
# 이후에는 첫 화면이 실제로 쓰는 6개만 호출한다(40회 → 6회). decline_idx와 같은 구조.
_NAME2CODE = {}

def _fetch(codes, signgu_cd, year):
    """지정한 등급코드만 병렬 조회. 조회하면서 코드↔지표명을 학습한다."""
    if not codes:
        return []
    with ThreadPoolExecutor(max_workers=min(10, len(codes))) as ex:
        pairs = list(ex.map(lambda gc: (gc, _get_body(gc, signgu_cd, year)), codes))
    out = []
    for gc, b in pairs:
        if b and b.get("gradeMean"):
            _NAME2CODE[_norm(b["gradeMean"])] = gc
            out.append({"gradeCd": gc, "sector": SECTOR.get(gc, "기타"),
                        "mean": b["gradeMean"], "value": _num(b["value"]),
                        "name": b.get("signguNm"), "year": b.get("year")})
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

def _covers(rows, wanted):
    """축소 조회 결과가 필요한 지표를 전부 담았는지 검증(app._find_grade와 같은 매칭 규칙)."""
    names = [_norm(r.get("mean")) for r in rows]
    return all(any(_norm(k) in nm for k in keys for nm in names) for keys in wanted)

def sigungu_indicators(signgu_cd, year="2016", max_codes=40, wanted=None, required=None):
    """GRADE00001~40 등급 지표 목록(코드 순서 유지).

    wanted = 축소 조회할 지표들, required = 그중 반드시 있어야 하는 것(없으면 전체 스캔).
    구분하는 이유: 신규주택비율·노령화지수·공가율은 데이터가 없는 시군구가 있어서
    이걸 필수로 걸면 매번 전체 스캔으로 떨어져 축소가 무의미해진다. 종합판정에 쓰는
    3대 지표만 필수로 본다."""
    if wanted:
        codes = _codes_for(wanted)
        if codes:
            narrow = _fetch(codes, signgu_cd, year)
            if _covers(narrow, required or wanted):
                return narrow
            # 필수 지표를 못 채움 → 전체 스캔으로 폴백
    return _fetch([f"GRADE{n:05d}" for n in range(1, max_codes + 1)], signgu_cd, year)
