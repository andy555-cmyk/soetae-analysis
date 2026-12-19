"""쇠퇴 분석 시스템 - 웹앱.
브라우저에서 주소 입력 -> 뒤에서 지오코딩/상권/쇠퇴등급/빈점포 API 호출 -> 리포트 표시.
실행: pip install -r requirements.txt && (키 환경변수 설정) && python app.py -> http://localhost:5000
정부 API는 CORS로 브라우저 직접호출 불가 -> 이 백엔드가 대신 호출한다.

프런트엔드(PAGE)는 파트너 프로토타입(city-analyzer, Next.js)의 디자인을 1:1 재현:
Noto Sans KR + 뉴트럴/슬레이트 팔레트 + 종합판정 카드(빨강/초록) + 3대 지표 카드 + 지도/메모 레이아웃.
백엔드에 종합판정(compute_verdict)을 추가해 프로토타입의 mock 판정을 실데이터로 작동시킴.
등급 방향은 전국 상대등급 해석(증감률↑=양호, 노후율↑=쇠퇴)을 적용하고 화면에 명시(잠정)."""
import os
from flask import Flask, request, jsonify
import geocode, commercial, decline_grade, decline_idx, vacancy, building, config, kosis, areacode

app = Flask(__name__)
_GRADE_CACHE = {}       # 시군구+연도 쇠퇴등급 캐시 — 첫 화면용 축소분
_GRADE_FULL_CACHE = {}  # 시군구+연도 쇠퇴등급 캐시 — 상세 카드용 전체 40개(/api/grades가 채움)
_IDX_CACHE = {}         # 시군구+연도 쇠퇴지표(실측값) 캐시(정적)
DC = config.DECLINE_CRITERIA  # 법정 기준(인구20%/사업체5%/노후50%, 2개 충족)

# 첫 화면(종합판정·자동태그·공가율)이 실제로 쓰는 지표만 추린 목록.
# 이걸 넘기면 진단 1회당 정부 API 호출이 80회 → 9회로 줄어든다. 나머지 상세 40개 등급은
# /api/grades가 화면을 그린 뒤 따로 가져온다. data.go.kr 일 10,000회 한도를 지키기 위한 조치.
GRADE_WANTED = [
    ("인구변화율(주민등록", "인구순이동률", "인구변화율"),
    ("총사업체수증감률", "총종사자수증감률"),
    ("노후건축물비율", "노후주택비율"),
    ("신규주택비율",),   # 아래 3개는 자동태그·공가율 배지용 — 없는 시군구가 있어 필수로 걸지 않는다
    ("노령화지수",),
    ("공가율",),
]
GRADE_REQUIRED = GRADE_WANTED[:3]   # 종합판정에 쓰는 3대 지표만 필수
IDX_WANTED = [
    ("인구변화율(주민등록", "인구순이동률", "인구변화율"),
    ("총사업체수증감", "총종사자수증감"),
    ("노후건축물비율", "노후주택비율"),
]

GRADE_LABEL = {"A":"양호","B":"주의","C":"경계","D":"쇠퇴 진행","E":"쇠퇴 심각","–":"미상"}

def _signgu_from_geo(geo):
    ld = geo.get("ldongCd") or geo.get("emd_code")
    if ld: return str(ld)[:5]
    return None

def _find_grade(grades, *keys):
    """grades에서 mean에 keys 중 하나가 포함된 지표의 (등급값 int, 표기명) 반환.
    정부 API의 '률'/'율' 표기 혼용(총사업체수증감율 등)을 정규화해 매칭한다."""
    def _norm(s): return (s or "").replace("률", "율")
    for k in keys:
        nk = _norm(k)
        for g in grades:
            m = g.get("mean") or ""
            if nk in _norm(m):
                v = g.get("value")
                try: return int(v), m.replace(" 등급", "")
                except (TypeError, ValueError): return None, m.replace(" 등급", "")
    return None, None

def _band_increase(g):
    """증가형 지표(등급 1~10, 높을수록 양호)."""
    if g is None: return ("–", GRADE_LABEL["–"], False)
    if g >= 9: return ("A", GRADE_LABEL["A"], False)
    if g >= 7: return ("B", GRADE_LABEL["B"], False)
    if g >= 5: return ("C", GRADE_LABEL["C"], False)
    if g >= 3: return ("D", GRADE_LABEL["D"], True)
    return ("E", GRADE_LABEL["E"], True)

def _band_old(g):
    """노후형 지표(등급 1~10, 높을수록 노후=쇠퇴)."""
    if g is None: return ("–", GRADE_LABEL["–"], False)
    if g <= 2: return ("A", GRADE_LABEL["A"], False)
    if g <= 4: return ("B", GRADE_LABEL["B"], False)
    if g <= 6: return ("C", GRADE_LABEL["C"], False)
    if g <= 8: return ("D", GRADE_LABEL["D"], True)
    return ("E", GRADE_LABEL["E"], True)

def _band_real_decline(v, thr):
    """실측 기간 변화율(%). 음수=감소 추세 신호. 단일 값이라 법정 30년/10년 누적기준은 판정 불가 → 방향(감소) 신호로만 표시."""
    if v is None: return ("–", GRADE_LABEL["–"], False)
    if v <= -5: return ("E", "감소 뚜렷", True)
    if v <= -1: return ("D", "감소 추세", True)
    if v < 0: return ("C", "소폭 감소", True)
    if v < 1: return ("B", "보합", False)
    return ("A", "증가", False)

def _band_real_old(v):
    """실측 노후건축물 비율(%). 50% 이상이면 법정 충족."""
    if v is None: return ("–", GRADE_LABEL["–"], False)
    if v >= 70: return ("E", "쇠퇴 심각", True)
    if v >= 60: return ("D", "쇠퇴 진행", True)
    if v >= 50: return ("C", "경계", True)
    if v >= 40: return ("B", "주의", False)
    return ("A", "양호", False)

def _band_legal_pop(drop, met):
    """인구 법정 판정 표시 밴드. drop=30년 최대 대비 감소율(%), 높을수록 쇠퇴."""
    if not met:
        return ("B", "주의", False) if drop >= 10 else ("A", "양호", False)
    if drop >= 40: return ("E", "쇠퇴 심각", True)
    if drop >= 30: return ("D", "쇠퇴 진행", True)
    return ("C", "경계", True)

def _mk_pop_legal(pl):
    """KOSIS 30년 시계열로 인구 기준을 '법정 직접판정'한 지표. 시행령 제17조."""
    letter, status, dec = _band_legal_pop(pl["drop_pct"], pl["met"])
    peak = f'{pl["peak_year"]}년 {int(pl["peak_value"]):,}명'
    if pl["met_by_drop"]:
        crit = f'최근 30년 최대({peak}) 대비 {pl["drop_pct"]}% 감소. 법정 기준 20% 이상 → 충족.'
    elif pl["met_by_run"]:
        crit = f'최근 5년 중 {pl["consecutive_decline"]}년 연속 감소. 법정 기준 3년 연속 → 충족.'
    else:
        crit = (f'최근 30년 최대({peak}) 대비 {pl["drop_pct"]}% 감소, 연속 감소 {pl["consecutive_decline"]}년. '
                f'법정 기준(20% 이상 또는 3년 연속) 미달.')
    return {"code":"POP", "label":"인구 변화", "source_name":f'주민등록인구 {pl["years"]} · KOSIS',
            "mode":"실측", "verdict_label":("법정 충족" if pl["met"] else "법정 미충족"),
            "display_value":pl["drop_pct"], "display_unit":"%",
            "grade":None, "letter":letter, "status":status, "is_decline":dec,
            "direction":"legal_pop", "criterion":crit, "legal":pl}

def _mk(code, label, direction, real, grade_v, grade_name, real_keys, grade_default):
    """지표 1개 구성. 실측값(real) 있으면 법정 기준으로, 없으면 등급기반으로."""
    rv, rname, runit = decline_idx.find_value(real, *real_keys) if real else (None, None, None)
    if rv is not None:
        if direction == "old":
            letter, status, dec = _band_real_old(rv)
            crit = f"준공 20년 이상 노후건축물 비율 {round(rv,1)}%. 법정 기준 50% 이상이면 쇠퇴 충족(직접 판정 가능)."
            vlabel = "법정 충족" if dec else "법정 미충족"
        else:
            thr = DC["population_drop_pct"] if code == "POP" else DC["business_drop_pct"]
            letter, status, dec = _band_real_decline(rv, thr)
            crit = f"실측 기간 변화율 {round(rv,1)}%(음수=감소). 법정 쇠퇴(최근 30년·10년 최대 대비 감소)는 지표 시계열 연동 시 확정."
            vlabel = "감소 추세" if dec else "증가·유지"
        unit = runit or "%"
        return {"code":code, "label":label, "source_name":rname or grade_default,
                "mode":"실측", "verdict_label":vlabel, "display_value":round(rv,1), "display_unit":unit,
                "grade":grade_v, "letter":letter, "status":status, "is_decline":dec,
                "direction":direction, "criterion":crit}
    # 폴백: 등급기반
    if direction == "old":
        letter, status, dec = _band_old(grade_v)
        crit = "전국 상대등급(1~10) · 등급 높을수록 노후 건축물 비중 큼. 법정 기준: 노후건축물 50% 이상."
    else:
        letter, status, dec = _band_increase(grade_v)
        crit = "전국 상대등급(1~10) · 등급 낮을수록 감소 우세. 법정 확정은 원본 증감률 연동 필요."
    return {"code":code, "label":label, "source_name":grade_name or grade_default,
            "mode":"상대등급", "display_value":grade_v, "display_unit":"/ 10 등급",
            "grade":grade_v, "letter":letter, "status":status, "is_decline":dec,
            "direction":direction, "criterion":crit}

def compute_verdict(grades, real=None, pop_legal=None):
    """3대 지표 종합판정.
    pop_legal(KOSIS 30년 시계열 판정)이 있으면 인구는 법정 직접판정으로 대체한다."""
    pop_g, pop_gn = _find_grade(grades, "인구변화율(주민등록", "인구순이동률", "인구변화율")
    biz_g, biz_gn = _find_grade(grades, "총사업체수증감률", "총종사자수증감률")
    bld_g, bld_gn = _find_grade(grades, "노후건축물비율", "노후주택비율")

    pop_ind = _mk_pop_legal(pop_legal) if pop_legal else _mk(
        "POP", "인구 변화", "increase", real, pop_g, pop_gn,
        ("인구변화율(주민등록", "인구순이동률", "인구변화율"), "인구변화율")
    indicators = [
        pop_ind,
        _mk("BIZ", "사업체 변화", "increase", real, biz_g, biz_gn,
            ("총사업체수증감", "총종사자수증감"), "총사업체수증감율"),
        _mk("BLDG", "노후 건축물", "old", real, bld_g, bld_gn,
            ("노후건축물비율", "노후주택비율"), "노후건축물비율"),
    ]
    decline_count = sum(1 for i in indicators if i["is_decline"])
    # 법정 확정(직접판정)과 단순 신호를 섞지 않는다. 시행령은 "3개 기준 중 2개 이상 충족"이고,
    # 사업체는 시계열이 없어 신호에 그치므로 이걸 한 숫자로 합치면 법정 요건을 과대 표시하게 된다.
    legal_met = sum(1 for i in indicators if i.get("verdict_label") == "법정 충족")
    legal_declining = legal_met >= 2
    letters = [i["letter"] for i in indicators]
    if decline_count >= 3:
        overall = "E"
    elif decline_count == 2:
        overall = "E" if "E" in letters else "D"
    elif decline_count == 1:
        overall = "C"
    else:
        overall = "A" if all(l == "A" for l in letters if l != "–") and "–" not in letters else "B"
    real_used = any(i["mode"] == "실측" for i in indicators)
    if real_used:
        if pop_legal:
            note = ("쇠퇴진단 실측지표 + KOSIS 주민등록인구 시계열 기반. "
                    "인구(최근 30년 최대 대비 감소율 또는 3년 연속 감소)와 노후건축물(20년 이상 50%)은 "
                    "「도시재생 활성화 및 지원에 관한 특별법 시행령」 제17조 기준으로 직접 판정했습니다. "
                    "사업체는 시계열 원본이 없어 실측 기간 변화율의 감소 방향만 쇠퇴 신호로 표시합니다. "
                    "법정 쇠퇴지역은 3개 기준 중 2개 이상 충족 시 해당합니다.")
        else:
            note = "쇠퇴진단 실측지표 기반. 노후건축물비율은 법정 50% 기준으로 직접 판정하고, 인구·사업체는 실측 기간 변화율의 감소 방향을 쇠퇴 신호로 표시했습니다. 법정 쇠퇴지역(최근 30년·10년 최대 대비 누적 감소) 최종 확정은 지표 시계열 원본 연동이 필요합니다."
    else:
        note = "전국 상대등급(1~10) 기반 잠정 종합판정입니다. 증감률↑=양호, 노후율↑=쇠퇴로 해석했으며, 법정 활성화지역 지정 여부는 원본 증감률 데이터 연동 후 확정됩니다."
    return {
        "overall_grade": overall,
        "overall_label": GRADE_LABEL.get(overall, "미상"),
        "decline_count": decline_count,
        "legal_met": legal_met,
        "legal_declining": legal_declining,
        "is_declining": decline_count >= 2,
        "indicators": indicators,
        "real_used": real_used,
        "basis_note": note,
    }

def compute_tags(comm, grades, verdict):
    """실데이터로 지역 특성 자동 태그를 산출. (label, tone) 리스트."""
    tags = []
    total = (comm or {}).get("total_stores", 0) or 0
    if total >= 400: tags.append(["상권 밀집", "hot"])
    elif total >= 150: tags.append(["상권 보통", "mid"])
    elif total > 0: tags.append(["상권 희소", "cool"])
    old_v, _ = _find_grade(grades, "노후건축물비율", "노후주택비율")
    if old_v is not None:
        if old_v >= 7: tags.append(["노후 주거 밀집", "warn"])
        elif old_v <= 3: tags.append(["신축 우세", "cool"])
    new_v, _ = _find_grade(grades, "신규주택비율")
    if new_v is not None and new_v >= 7: tags.append(["신규 개발 활발", "good"])
    aged_v, _ = _find_grade(grades, "노령화지수")
    if aged_v is not None and aged_v >= 7: tags.append(["고령화 심화", "warn"])
    if verdict:
        pop = next((i for i in verdict["indicators"] if i["code"] == "POP"), None)
        if pop and pop.get("letter") not in (None, "–"):
            tags.append(["인구 감소 우세", "warn"] if pop["is_decline"] else ["인구 유지·증가", "good"])
        tags.append(["쇠퇴 우려 지역", "warn"] if verdict["is_declining"] else ["정량 안정권", "good"])
    return tags

def _fetch_year(signgu, year):
    """해당 시군구·연도의 (등급 축소분, 실측 지표). 캐시 적중 시 정부 API 호출 0회."""
    ck = f"{signgu}_{year}"; ick = f"idx_{signgu}_{year}"
    # 상세(전체 40개)를 이미 받아둔 시군구면 그걸 그대로 쓴다 → 추가 호출 0회
    if ck not in _GRADE_CACHE and ck in _GRADE_FULL_CACHE:
        _GRADE_CACHE[ck] = _GRADE_FULL_CACHE[ck]
    need_g = ck not in _GRADE_CACHE; need_i = ick not in _IDX_CACHE
    if need_g or need_i:
        # 등급·실측 두 조회를 동시 실행(신규 시군구 첫 조회 지연 절반으로)
        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max_workers=2) as _ex:
            _fg = _ex.submit(decline_grade.sigungu_indicators, signgu, year, 40, GRADE_WANTED, GRADE_REQUIRED) if need_g else None
            _fi = _ex.submit(decline_idx.sigungu_values, signgu, year, 40, IDX_WANTED) if need_i else None
            # 조회 중 예외(스로틀링 등)는 저장하지 않는다 — 빈 결과가 재시작 전까지 남아 「등급 자료 없음」이 굳던 것(12/20)
            if _fg is not None:
                try: _GRADE_CACHE[ck] = _fg.result()
                except Exception: pass
            if _fi is not None:
                try: _IDX_CACHE[ick] = _fi.result()
                except Exception: pass
    return _GRADE_CACHE.get(ck, []), _IDX_CACHE.get(ick, [])

def _parse_poly(s):
    """'lat,lon;lat,lon;...' → [[lat, lon], ...]. 꼭짓점 3개 미만이면 None."""
    pts = []
    for part in (s or "").split(";"):
        if not part.strip():
            continue
        try:
            a, b = part.split(",")
            pts.append([float(a), float(b)])
        except ValueError:
            return None
    return pts if len(pts) >= 3 else None

def diagnose(address=None, radius=500, year="2023", latlon=None, poly=None):
    if poly:  # 구역계(폴리곤) 진단 — 중심점은 역지오코딩, 상권은 폴리곤 내부만 집계
        c, r = commercial.polygon_centroid_radius(poly)
        latlon = latlon or c
        radius = max(radius or 0, r or 0)   # 폴리곤을 감싸는 원으로 넉넉히 받아온 뒤 걸러낸다
    if latlon:  # 지도 클릭 지점 진단(역지오코딩)
        geo = geocode.reverse_geocode(latlon[0], latlon[1])
        if not geo:
            return {"error": "클릭한 지점의 주소를 확인하지 못했습니다. 지도 안 육지 지점을 눌러주세요."}
        address = geo.get("address") or address or "지도 선택 지점"
    else:
        geo = geocode.geocode(address)
        if not geo:
            # geocode.py가 실제로 채우는 변수명은 _LAST_VWORLD_DEBUG다.
            # 예전엔 _LAST_GEO_DEBUG를 읽어서 실패 원인이 항상 (None)으로만 찍혔다.
            dbg = getattr(geocode, "_LAST_VWORLD_DEBUG", None)
            hint = ""
            if isinstance(dbg, dict):
                hint = f" (VWorld {dbg.get('status') or dbg.get('http')}: {dbg.get('error') or dbg.get('raw') or ''})"
            return {"error": f"주소를 좌표로 변환하지 못했습니다. 지번·도로명 표기를 바꿔 다시 시도해 주세요.{hint}"}
    rows = commercial.stores_in_radius(geo["lon"], geo["lat"], radius) or []
    zone = None
    if poly:
        radius_rows = len(rows)
        inside, unknown = commercial.filter_in_polygon(rows, poly)
        zone = {"vertex_count": len(poly),
                "area_m2": round(commercial.polygon_area_m2(poly)),
                "search_radius": radius,
                "stores_in_radius": radius_rows,
                "stores_in_zone": len(inside),
                "no_coord": unknown,
                "fallback": False}
        if radius_rows and unknown == radius_rows:
            # 점포 좌표를 한 건도 못 읽음(응답 필드명 변경 등) → 0개로 보여주지 말고
            # 반경 집계로 되돌리고 화면에 사유를 밝힌다. 조용히 틀리는 것보다 낫다.
            zone["fallback"] = True
            zone["stores_in_zone"] = radius_rows
        else:
            rows = inside
    comm = commercial.summarize(rows) if rows else {"total_stores":0,"by_major_category":{},"note":""}
    key = f"{round(geo['lat'],4)}_{round(geo['lon'],4)}_{radius}"
    snap_path = f"snapshots/{key}.json"
    prev = vacancy.load(snap_path)
    cur = {"date": __import__("datetime").date.today().isoformat(),
           "lon":geo["lon"],"lat":geo["lat"],"radius":radius,"count":len(rows),
           "ids":{r.get("bizesId"):{"nm":r.get("bizesNm")} for r in rows}}
    if prev:
        vac = vacancy.compare(prev, cur); vac["has_prev"]=True
    else:
        vacancy.save(cur, snap_path)
        vac = {"has_prev":False, "base_date":cur["date"], "base_count":cur["count"]}
    signgu = _signgu_from_geo(geo)
    raw_code, area_name = signgu, (geo.get("sigungu") or "")
    grades = []; idx_vals = []; year_used = year; year_note = None; grade_note = None
    if signgu:
        # 등급표 코드는 지오코더 코드와 다를 때가 있다(일반구 → 시 · 전북 52 → 45 · 전남광주통합 12 → 옛 46/29). areacode.py 참고
        cands = areacode.grade_candidates(signgu, area_name)
        for cand in cands:
            grades, idx_vals = _fetch_year(cand, year)
            if grades:
                signgu = cand
                break
        else:
            if cands:
                signgu = cands[0]   # 어느 후보도 등급이 없으면(그해 미공표·일시 실패) 아래 연도 되짚기는 가장 맞을 코드로 — 0개가 확인된 원래 코드로 헛호출하지 않게
                grades, idx_vals = _fetch_year(signgu, year)
        # 노후건축물비율은 이 앱에서 유일하게 법정 직접판정이 가능한 지표다. 빠지면 "법정 충족"
        # 판정 자체를 못 하고 등급 폴백으로 종합등급이 과대해진다.
        # 빠지는 원인은 대부분 '연도에 데이터가 없어서'가 아니라 data.go.kr 스로틀링에 걸린
        # 일시적 호출 실패다(구버전이 81회를 한꺼번에 쏘던 시절 산청이 실제로 이렇게 틀어졌다).
        # 그래서 ①같은 연도 재조회를 먼저 시도하고 ②그래도 없을 때만 직전 연도로 후퇴한다.
        if decline_idx.find_value(idx_vals, "노후건축물비율", "노후주택비율")[0] is None:
            _IDX_CACHE.pop(f"idx_{signgu}_{year}", None)   # 불완전 응답을 캐시에 남기지 않는다
            grades, idx_vals = _fetch_year(signgu, year)
            for back in (1, 2):
                if decline_idx.find_value(idx_vals, "노후건축물비율", "노후주택비율")[0] is not None:
                    break
                try:
                    alt = str(int(year) - back)
                except ValueError:
                    break
                g2, i2 = _fetch_year(signgu, alt)
                if decline_idx.find_value(i2, "노후건축물비율", "노후주택비율")[0] is not None:
                    grades, idx_vals, year_used = g2, i2, alt
                    year_note = (f"{year}년 노후건축물비율 실측을 두 번 조회했으나 받지 못해 "
                                 f"{alt}년 기준으로 진단했습니다. (법정 직접판정이 가능한 유일한 지표입니다)")
                    break
        # 노후건축물비율(VALUE00037) 이상치 폴백 — 값은 있는데 원자료가 결함인 경우(산청 2023).
        # 위 missing 폴백이 못 잡는 케이스다. 이 지표 하나만, 전체 연도가 아니라 인접연도만 조회한다.
        try:
            _ob = decline_idx.old_building_robust(signgu, year_used)
        except Exception:
            _ob = None
        if _ob and _ob.get("year_note") and _ob.get("value") is not None:
            for _v in idx_vals:
                if "노후건축물비율" in (_v.get("name") or ""):
                    _v["value"] = _ob["value"]
                    break
            year_note = ((year_note + " ") if year_note else "") + _ob["year_note"]
    gonga = next((int(g["value"]) for g in grades if "공가율" in (g["mean"] or "")), None)
    vac["gonga"] = gonga
    # 인구는 KOSIS 30년 시계열로 법정 직접판정을 시도한다(실패 시 None → 기존 신호 표기로 폴백)
    pop_legal = None
    if signgu:
        try:
            pop_legal = kosis.population_legal(areacode.legacy_code(raw_code, area_name), year_used)
        except Exception:
            pop_legal = None
    verdict = compute_verdict(grades, idx_vals, pop_legal) if (grades or idx_vals) else None
    tags = compute_tags(comm, grades, verdict)
    no_grade = (bool(signgu) and not grades)  # 시군구는 잡혔으나 등급 데이터 미제공(예: 울산 일부)
    try:
        bld = building.title_info(geo.get("ldongCd"), address)  # 건축물대장 표제부(노후연수 등)
    except Exception:
        bld = None
    return {"address":address, "lat":geo["lat"], "lon":geo["lon"],
            "sigungu":geo.get("sigungu"), "emd":geo.get("emd"), "radius":radius,
            "commercial":comm, "vacancy":vac, "zone":zone,
            "diagnosis":verdict, "tags":tags, "no_grade":no_grade, "building":bld,
            "grade_area":(areacode.city_name(area_name) if areacode.is_city_level(raw_code, signgu) else geo.get("sigungu")),
            "grade_note": (areacode.grade_note(raw_code, signgu, area_name, year_used) if raw_code and grades else None), "grade_code": signgu, "trend_code": (areacode.legacy_code(raw_code, area_name) if raw_code else None),
            "grade_year":year_used, "year_requested":year, "year_note":year_note,
            # 어느 지오코더가 응답했는지(vworld / kakao / vworld_rev). VWorld 간헐 실패 시
            # 카카오 폴백이 실제로 물렸는지 확인할 방법이 이것뿐이다(미결 9).
            "geocoder": geo.get("source"), "pop_legal": pop_legal,
            "sigungu_code": raw_code}   # 예전 그대로(지오코더 코드) — 등급표 코드는 grade_code, 인구 추이는 trend_code
            # grades_by_sector(상세 40개)는 응답에 싣지 않는다 → 화면을 먼저 그리고 /api/grades가 채운다

@app.route("/health")
def health():
    import requests as _rq
    out = {}
    tests = {
        "vworld": ("https://api.vworld.kr/req/address",
                   {"service":"address","request":"getcoord","version":"2.0","crs":"epsg:4326",
                    "type":"parcel","address":"부산광역시 기장군 기장읍 동부리 487","format":"json",
                    "key":config_get("VWORLD_KEY")}),
        "sbiz": ("https://apis.data.go.kr/B553077/api/open/sdsc2/storeListInRadius",
                 {"serviceKey":config_get("SBIZ_SERVICE_KEY"),"radius":500,"cx":129.2136,"cy":35.2473,
                  "type":"json","pageNo":1,"numOfRows":1}),
    }
    for name,(url,params) in tests.items():
        try:
            r = _rq.get(url, params=params, timeout=15)
            out[name] = {"http": r.status_code, "body": r.text[:120]}
        except Exception as e:
            out[name] = {"error": str(e)[:120]}
    return jsonify(out)

def config_get(k):
    import config
    return getattr(config, k, "")

@app.route("/api/diagnose")
def api_diagnose():
    addr = request.args.get("address","").strip()
    radius = int(request.args.get("radius", 500))
    year = request.args.get("year", "2023")
    lat = request.args.get("lat"); lon = request.args.get("lon")
    poly = _parse_poly(request.args.get("poly"))
    try:
        if poly:         # 구역계(폴리곤) — 그 구역 내부만 집계
            ll = (float(lat), float(lon)) if lat and lon else None
            return jsonify(diagnose(radius=radius, latlon=ll, year=year, poly=poly))
        if lat and lon:  # 지도 클릭 지점
            return jsonify(diagnose(radius=radius, latlon=(float(lat), float(lon)), year=year))
        if not addr:
            return jsonify({"error":"주소를 입력하세요."})
        return jsonify(diagnose(addr, radius, year))
    except Exception as e:
        return jsonify({"error": f"오류: {e}"})

@app.route("/api/grades")
def api_grades():
    """상세 등급 40개(부문별). 첫 화면을 그린 뒤 따로 호출된다 — 진단 응답을 붙잡아두지 않기 위함."""
    signgu = request.args.get("code", "").strip()
    year = request.args.get("year", "2023")
    if not signgu:
        return jsonify({"error": "시군구 코드가 없습니다."})
    try:
        ck = f"{signgu}_{year}"
        if ck not in _GRADE_FULL_CACHE:
            _GRADE_FULL_CACHE[ck] = decline_grade.sigungu_indicators(signgu, year)
        rows = _GRADE_FULL_CACHE[ck]
        by_sector = {}
        for g in rows:
            by_sector.setdefault(g["sector"], []).append(
                {"name": (g["mean"] or "").replace(" 등급",""),
                 "value": int(g["value"]) if g["value"] else None})
        return jsonify({"grades_by_sector": by_sector, "grade_count": len(rows)})
    except Exception as e:
        return jsonify({"error": f"등급 조회 오류: {e}"})

@app.route("/api/trend")
def api_trend():
    code = request.args.get("code", "").strip()
    if not code:
        return jsonify({"error": "시군구 코드가 없습니다."})
    # 12/20: 전남광주통합 새 번호(12xxx)는 통계청 시계열이 옛 번호(46·29)에만 있다 — 이름(name)이 오면 옛 번호로(데이즈 등 바깥 호출용)
    code = areacode.legacy_code(code, request.args.get("name", ""))
    # 연도 범위를 열어둔다. 화면은 기본 10개년이면 충분하지만, 법정 쇠퇴 판정은
    # "최근 30년 최대 대비 20% 감소"를 요구하므로 그때는 훨씬 긴 구간이 필요하다.
    try:
        sy = int(request.args.get("sy", 2014))
        ey = int(request.args.get("ey", 2023))
    except ValueError:
        return jsonify({"error": "연도 형식이 잘못되었습니다."})
    try:
        return jsonify(kosis.trends(code, sy, ey))
    except Exception as e:
        return jsonify({"error": f"추이 조회 오류: {e}"})

@app.route("/")
def index():
    # PAGE에는 Jinja 문법이 없으므로 문자열 치환만 사용(브레이스 충돌 방지)
    return PAGE.replace("__KAKAO_JS_KEY__", config.KAKAO_JS_KEY or "")

PAGE = r"""<!doctype html><html lang=ko><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>도시쇠퇴 분석 — City Analyzer</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@300;400;500;600;700;900&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script defer src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey=__KAKAO_JS_KEY__&autoload=false"></script>
<style>
:root{
  --bg:#fafafa; --fg:#0a0a0a; --card:#ffffff;
  --n50:#fafafa; --n100:#f5f5f5; --n200:#e5e5e5; --n300:#d4d4d4; --n400:#a3a3a3;
  --n500:#737373; --n600:#525252; --n700:#404040; --n800:#262626; --n900:#171717; --n950:#0a0a0a;
  --border:#e5e5e5; --muted:#f4f4f5; --accent:#0f172a;
  --gA:#10b981; --gB:#84cc16; --gC:#f59e0b; --gD:#ea580c; --gE:#dc2626;
  --red50:#fef2f2; --red200:#fecaca; --red600:#dc2626; --red700:#b91c1c;
  --em50:#ecfdf5; --em200:#a7f3d0; --em600:#059669; --em700:#047857;
  --shadow:0 1px 2px 0 rgba(0,0,0,.05);
  --shadow-md:0 4px 6px -1px rgba(0,0,0,.07),0 2px 4px -2px rgba(0,0,0,.05);
}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);
  font-family:'Noto Sans KR',system-ui,-apple-system,'Malgun Gothic',sans-serif;
  font-feature-settings:"ss03","cv11";
  -webkit-font-smoothing:antialiased;line-height:1.5}
.wrap{max-width:1024px;margin:0 auto;padding:64px 24px 96px}
a{color:inherit;text-decoration:none}
svg{display:inline-block;vertical-align:middle}

/* 히어로 */
.eyebrow{font-size:12px;font-weight:600;letter-spacing:.1em;text-transform:uppercase;color:var(--n500)}
h1{margin:12px 0 0;font-size:44px;line-height:1.1;font-weight:700;letter-spacing:-.025em}
h1 .g{background:linear-gradient(90deg,#171717,#737373);-webkit-background-clip:text;background-clip:text;color:transparent}
.lead{margin:20px 0 0;max-width:640px;font-size:16px;line-height:1.7;color:var(--n600)}

/* 검색 */
.searchwrap{margin-top:40px}
.searchbar{display:flex;align-items:center;gap:12px;background:var(--card);border:1px solid var(--n200);
  border-radius:16px;box-shadow:var(--shadow);padding:16px 20px}
.searchbar .sicon{color:var(--n400);flex:0 0 auto}
input#addr{flex:1;min-width:0;border:0;outline:0;background:transparent;font-size:18px;color:var(--fg);font-family:inherit}
input#addr::placeholder{color:var(--n400)}
.gobtn{flex:0 0 auto;border:0;border-radius:12px;background:var(--accent);color:#fff;font-family:inherit;
  font-size:15px;font-weight:600;padding:11px 22px;cursor:pointer;transition:opacity .15s,transform .05s}
.gobtn:hover{opacity:.9} .gobtn:active{transform:scale(.98)} .gobtn:disabled{opacity:.5;cursor:default}
.searchmeta{display:flex;flex-wrap:wrap;align-items:center;gap:14px;margin:14px 2px 0}
.radiobar{display:inline-flex;background:var(--n100);border:1px solid var(--n200);border-radius:10px;padding:3px;gap:2px}
.radiobar button{border:0;background:transparent;font-family:inherit;font-size:13px;font-weight:500;color:var(--n600);
  padding:6px 12px;border-radius:7px;cursor:pointer;transition:.12s}
.radiobar button.on{background:var(--card);color:var(--fg);box-shadow:var(--shadow);font-weight:600}
.hint{font-size:13px;color:var(--n500)}

/* 사례지역 */
.quick{margin-top:40px}
.quick .qt{font-size:12px;font-weight:500;letter-spacing:.05em;text-transform:uppercase;color:var(--n500);margin-bottom:12px}
.qrow{display:flex;flex-wrap:wrap;gap:8px}
.qchip{display:inline-flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--n200);
  border-radius:999px;padding:8px 16px;font-size:14px;cursor:pointer;transition:border-color .15s,box-shadow .15s}
.qchip:hover{border-color:var(--n400);box-shadow:var(--shadow)}
.qchip .qn{font-weight:500}
.qchip .qs{color:var(--n500)}
.qchip .qa{color:var(--n400);transition:transform .15s}
.qchip:hover .qa{transform:translateX(2px)}

/* 특징 카드 */
.feats{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-top:64px}
.feat{background:var(--card);border:1px solid var(--n200);border-radius:16px;padding:20px}
.feat .fi{color:var(--n500)}
.feat h3{margin:12px 0 0;font-size:14px;font-weight:600}
.feat p{margin:4px 0 0;font-size:12px;line-height:1.7;color:var(--n600)}

/* 결과 */
#out{margin-top:40px;display:flex;flex-direction:column;gap:24px}
.backrow{display:flex;align-items:center;gap:8px;color:var(--n500);font-size:14px;cursor:pointer;width:max-content}
.backrow:hover{color:var(--fg)}

/* 종합판정 카드 */
.summary{border-radius:16px;border:1px solid;padding:24px;box-shadow:var(--shadow)}
.summary.bad{border-color:var(--red200);background:var(--red50)}
.summary.good{border-color:var(--em200);background:var(--em50)}
.summary .row{display:flex;align-items:flex-start;gap:16px}
.summary .ibox{width:48px;height:48px;flex:0 0 auto;border-radius:12px;display:flex;align-items:center;justify-content:center;color:#fff}
.summary.bad .ibox{background:var(--red600)} .summary.good .ibox{background:var(--em600)}
.summary .mid{flex:1;min-width:0}
.summary .rt{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 12px}
.summary h2{margin:0;font-size:20px;font-weight:700;letter-spacing:-.02em}
.summary .sub{font-size:12px;color:var(--n500)}
.summary .live{color:var(--em700);font-weight:600}
.summary .verdict{margin:10px 0 0;font-size:16px;font-weight:500}
.summary.bad .vkey{color:var(--red700)} .summary.good .vkey{color:var(--em700)}
.summary .vsub{color:var(--n600);margin-left:6px}
.gradebadge{flex:0 0 auto;align-self:flex-start;border-radius:12px;padding:7px 14px;font-size:14px;font-weight:700;color:#fff}
.gradebadge .gl{font-weight:400;opacity:.85;margin-left:4px}

/* 3대 지표 카드 */
.indgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}
.indcard{background:var(--card);border:1px solid var(--n200);border-radius:16px;padding:24px;box-shadow:var(--shadow)}
.indcard .ih{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.indcard .il{font-size:16px;font-weight:600}
.indcard .iy{margin:2px 0 0;font-size:12px;color:var(--n500)}
.pill{flex:0 0 auto;border-radius:999px;padding:4px 10px;font-size:12px;font-weight:700;color:#fff;white-space:nowrap}
.indcard .big{display:flex;align-items:baseline;gap:6px;margin-top:20px}
.indcard .bigv{font-size:38px;font-weight:700;letter-spacing:-.02em;line-height:1}
.indcard .bigu{font-size:15px;color:var(--n500)}
.critbox{display:flex;align-items:flex-start;gap:8px;margin-top:16px;background:var(--n50);border-radius:8px;padding:12px;font-size:12px}
.critbox .ci{flex:0 0 auto;margin-top:1px}
.critbox .ct{font-weight:600}
.critbox.bad .ct{color:var(--red700)} .critbox.good .ct{color:var(--em700)}
.critbox .cd{margin:2px 0 0;line-height:1.6;color:var(--n600)}
.meter{margin-top:14px}
.mtrack{position:relative;height:12px;background:var(--n100);border-radius:99px;overflow:hidden}
.mfill{position:absolute;top:0;bottom:0;left:0;border-radius:99px}
.mthr{position:absolute;top:0;bottom:0;width:2px;background:var(--n700);z-index:2}
.mzero{position:absolute;top:0;bottom:0;left:50%;width:2px;background:var(--n400);z-index:2;transform:translateX(-1px)}
.mdiv{position:absolute;top:0;bottom:0;border-radius:99px}
.mcap{display:flex;justify-content:space-between;margin-top:6px;font-size:10.5px;color:var(--n400)}
.mcap .mthrlab{color:var(--n600);font-weight:600}
/* 연도별 실측 추이 차트 */
.trendbox:empty{display:none}
.trendbox{margin-top:16px;padding-top:14px;border-top:1px solid var(--n100)}
.ttitle{font-size:12px;font-weight:600;color:var(--n700);margin-bottom:8px;display:flex;align-items:baseline;gap:6px}
.ttitle span{color:var(--n400);font-weight:400;font-size:11px}
.ttitle b{margin-left:auto;font-weight:700;font-size:12px;font-variant-numeric:tabular-nums}
.trendwrap{display:flex;gap:6px}
.tcyax{display:flex;flex-direction:column;justify-content:space-between;font-size:10px;color:var(--n400);text-align:right;min-width:34px;padding:2px 0}
.tcplot{flex:1;min-width:0}
.tcxax{display:flex;justify-content:space-between;font-size:10px;color:var(--n400);margin:4px 0 0 40px}
.sigstrip{display:flex;gap:10px;margin:0 0 16px}
.sigchip{flex:1;display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--n200);border-radius:12px;padding:11px 14px;font-size:13px;box-shadow:var(--shadow)}
.sigchip .sdot{width:9px;height:9px;border-radius:50%;flex:0 0 auto}
.sigchip .slab{font-weight:500;color:var(--n700)}
.sigchip .sval{margin-left:auto;font-weight:700;font-variant-numeric:tabular-nums}
/* 전국 상대등급 게이지 */
.gauge{margin-top:20px}
.gauge .gl2{display:flex;justify-content:space-between;font-size:11px;color:var(--n400);margin-bottom:6px}
.gtrack{display:flex;gap:3px;height:34px}
.gseg{flex:1;border-radius:3px;background:var(--n100)}
.gseg.on{background:var(--accent)}
.gcap{margin-top:8px;font-size:11px;color:var(--n500);text-align:right}
.srcnote{margin-top:20px;display:flex;align-items:center;gap:6px;font-size:12px;color:var(--em700);font-weight:600}

/* 종합 핵심 진단(하단 대형) */
.coresum{background:linear-gradient(180deg,#ffffff,#fafafa);border:1px solid var(--n200);border-radius:20px;padding:32px;box-shadow:var(--shadow-md);margin-top:8px}
.coresum .ch{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.coresum .cic{width:40px;height:40px;flex:0 0 auto;border-radius:11px;display:flex;align-items:center;justify-content:center;color:#fff;background:var(--accent)}
.coresum .ct{font-size:22px;font-weight:700;letter-spacing:-.02em}
.coresum .cbadge{margin-left:auto;border-radius:12px;padding:8px 16px;font-size:16px;font-weight:700;color:#fff}
.coresum .cbadge .cl{font-weight:400;opacity:.85;margin-left:4px;font-size:13px}
.coresum .clead{margin:18px 0 0;font-size:16.5px;line-height:1.85;color:var(--n800)}
.coresum .clead b{font-weight:700;color:var(--fg)}
.csgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-top:22px}
.cscell{background:var(--card);border:1px solid var(--n200);border-radius:14px;padding:18px;text-align:center}
.cscell .csk{font-size:12px;color:var(--n500);font-weight:600}
.cscell .csv{font-size:30px;font-weight:700;letter-spacing:-.02em;margin-top:6px;line-height:1;font-variant-numeric:tabular-nums}
.cscell .css{font-size:12px;font-weight:600;margin-top:6px}
.coresum .cnext{margin-top:22px;background:var(--n50);border:1px solid var(--n200);border-radius:12px;padding:16px 18px;font-size:13.5px;line-height:1.75;color:var(--n700)}
.coresum .cnext b{color:var(--fg)}
@media(max-width:640px){.csgrid{grid-template-columns:1fr}.coresum{padding:22px}}

/* 카드 공통 */
.card{background:var(--card);border:1px solid var(--n200);border-radius:16px;padding:24px;box-shadow:var(--shadow)}
.sec2{display:grid;gap:24px;grid-template-columns:2fr 1fr}
.h3{margin:0 0 12px;font-size:14px;font-weight:600;color:var(--n700)}
.memo{font-size:14px;line-height:1.75}
.memo strong{font-weight:700}
.memo .bad{color:var(--red600)} .memo .good{color:var(--em600)}
.memo .note{margin-top:16px;font-size:12px;color:var(--n500)}
.mapcard{overflow:hidden;border:1px solid var(--n200);border-radius:16px;box-shadow:var(--shadow)}
#map{height:520px;width:100%}
.zonebar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 10px}
.zbtn{border:1px solid var(--n200);background:var(--card);color:var(--n700);font-family:inherit;font-size:13px;font-weight:600;border-radius:9px;padding:8px 12px;cursor:pointer}
.zbtn:hover{border-color:var(--n400)}
.zbtn.solid{background:var(--red600);border-color:var(--red600);color:#fff}
.zsel{border:1px solid var(--n200);background:var(--card);color:var(--n700);font-family:inherit;font-size:13px;border-radius:9px;padding:8px 10px}
.zfile{cursor:pointer;display:inline-flex;align-items:center}
.zfile input{display:none}
.drawstat{font-size:12px;color:var(--red700);margin:0 0 8px}
.drawinfo{font-size:12px;color:var(--n600);margin:0 0 10px}
.zonesum{background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:12px 14px;margin:0 0 16px;font-size:12.5px;line-height:1.7;color:#7c2d12}
.zonesum b{font-weight:700}
.zonesum.warnfb{background:var(--red50);border-color:var(--red200);color:var(--red700)}
.drawinfo b{color:var(--fg);font-weight:700}
.mapcard.drawing #map{cursor:crosshair}
.anatabs{display:flex;flex-wrap:wrap;gap:6px;background:var(--n100);border:1px solid var(--n200);border-radius:12px;padding:4px;margin:0 0 12px}
.tabpanel{display:flex;flex-direction:column;gap:24px}
.anascope{display:flex;align-items:center;flex-wrap:wrap;gap:6px;background:var(--n50);border:1px solid var(--n200);border-radius:10px;padding:10px 14px;margin:0 0 8px;font-size:12.5px;color:var(--n700)}
.anascope .asi{color:var(--n500);display:inline-flex}
.anascope b{font-weight:700;color:var(--fg)}
.anascope .assep{color:var(--n300)}
.anascope .asnote{margin-left:auto;color:var(--n500)}
.anatab{border:0;background:transparent;font-family:inherit;font-size:14px;font-weight:600;color:var(--n600);border-radius:9px;padding:9px 16px;cursor:pointer;display:inline-flex;align-items:center;gap:7px}
.anatab.on{background:var(--card);color:var(--fg);box-shadow:var(--shadow)}
.anatab.soon{color:var(--n500)}
.anatab .soonbadge{font-size:10px;font-weight:700;color:var(--n500);background:var(--n200);border-radius:6px;padding:2px 6px}
.soonpanel{border-style:dashed}
.soonhead{display:flex;align-items:center;gap:12px;margin-bottom:14px}
.soonic{color:var(--n400)}
.soontitle{font-size:18px;font-weight:700}
.soonsub{font-size:12px;color:var(--n500);margin-top:2px}
.soondesc{font-size:13px;line-height:1.7;color:var(--n700);background:var(--n50);border-radius:10px;padding:14px 16px}
.soondesc b{font-weight:700}
.soonnote{margin-top:12px;font-size:12px;color:var(--n500);line-height:1.6}
.leaflet-container{border-radius:0}

/* 카드 헤더 */
.chead{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:18px}
.chead .ct2{display:flex;align-items:center;gap:10px;font-size:16px;font-weight:600}
.chead .ci2{color:var(--n500)}
.chead .cn{font-size:12px;font-weight:500;color:var(--n600);background:var(--n100);border:1px solid var(--n200);border-radius:8px;padding:4px 10px}

/* 막대 리스트 */
.rows{display:flex;flex-direction:column;gap:10px}
.row{display:grid;grid-template-columns:150px 1fr 52px;align-items:center;gap:12px}
.row .rn{font-size:13px;color:var(--n700);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bar{height:8px;background:var(--n100);border-radius:99px;overflow:hidden}
.barf{height:100%;border-radius:99px;background:var(--accent)}
.barf.soft{background:var(--n700)}
.rv{font-size:13px;font-weight:600;text-align:right;color:var(--n700);font-variant-numeric:tabular-nums}
.rv .u{color:var(--n400);font-weight:400}
.cnote{margin-top:14px;font-size:12px;color:var(--n500);line-height:1.6}

/* 부문 */
.sector{margin-top:22px}
.sector:first-child{margin-top:0}
.sector .st{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:600;margin-bottom:12px}
.sector .st .c{color:var(--n400);font-weight:400;font-size:12px}
.sector .st .mean{margin-left:auto;color:var(--accent);font-weight:700;font-variant-numeric:tabular-nums}

/* 통계 배지 */
.stats{display:flex;flex-wrap:wrap;gap:10px}
.stat{min-width:92px;background:var(--n50);border:1px solid var(--n200);border-radius:12px;padding:12px 16px;text-align:center}
.stat .sv{font-size:20px;font-weight:700;letter-spacing:-.02em}
.stat .sk{font-size:11px;color:var(--n500);margin-top:2px}
.badge{display:inline-flex;align-items:center;gap:6px;background:var(--muted);border:1px solid var(--n200);color:var(--n700);
  border-radius:999px;padding:6px 12px;font-size:12px;font-weight:600}
.disc{margin-top:16px;padding-top:14px;border-top:1px solid var(--n200);font-size:11.5px;color:var(--n500);line-height:1.6}

.loading{display:flex;align-items:center;justify-content:center;gap:12px;color:var(--n500);font-size:14px;padding:40px}
.spin{width:20px;height:20px;border:2.5px solid var(--n200);border-top-color:var(--accent);border-radius:50%;animation:sp .7s linear infinite}
@keyframes sp{to{transform:rotate(360deg)}}
.err{background:var(--red50);border:1px solid var(--red200);color:var(--red700);border-radius:14px;padding:16px;font-size:14px}

.footer{margin-top:80px;border-top:1px solid var(--n200);padding-top:24px;font-size:12px;color:var(--n500);line-height:1.8}

/* 지역 특성 태그 */
.tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:16px}
.tag{border-radius:999px;padding:5px 11px;font-size:12px;font-weight:600;border:1px solid transparent}
.tag.hot{background:#fef2f2;color:#b91c1c;border-color:#fecaca}
.tag.warn{background:#fffbeb;color:#b45309;border-color:#fde68a}
.tag.mid{background:#f5f5f5;color:#404040;border-color:#e5e5e5}
.tag.cool{background:#f0fdfa;color:#0f766e;border-color:#ccfbf1}
.tag.good{background:#ecfdf5;color:#047857;border-color:#a7f3d0}

/* 툴바 / PDF */
.toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;justify-content:space-between}
.pdfbtn{display:inline-flex;align-items:center;gap:7px;border:1px solid var(--n200);background:var(--card);border-radius:10px;padding:9px 16px;font-family:inherit;font-size:13px;font-weight:600;color:var(--n700);cursor:pointer;transition:.15s}
.pdfbtn:hover{border-color:var(--n400);box-shadow:var(--shadow)}
.pdfbtn.solid{background:var(--accent);color:#fff;border-color:var(--accent)}
.pdfbtn.solid:hover{opacity:.9}
.pdfmini{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--n200);background:var(--card);border-radius:8px;padding:5px 10px;font-family:inherit;font-size:11.5px;font-weight:600;color:var(--n600);cursor:pointer;transition:.15s}
.pdfmini:hover{border-color:var(--n400);color:var(--fg)}

/* 상권 도넛 */
.donutwrap{display:flex;align-items:center;gap:22px;flex-wrap:wrap;margin-bottom:20px}
.donleg{display:flex;flex-direction:column;gap:7px;flex:1;min-width:190px}
.donleg .li{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--n700)}
.donleg .sw{width:10px;height:10px;border-radius:3px;flex:0 0 auto}
.donleg .lv{margin-left:auto;font-weight:600;font-variant-numeric:tabular-nums;color:var(--n600)}

/* 행정 자료 링크 */
.linkgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.linkc{display:block;border:1px solid var(--n200);border-radius:12px;padding:16px;transition:.15s;background:var(--card)}
.linkc:hover{border-color:var(--n400);box-shadow:var(--shadow)}
.linkc .lt{font-size:14px;font-weight:600}
.linkc .ld{margin-top:4px;font-size:12px;color:var(--n500);line-height:1.6}
.linkc .lg{margin-top:8px;font-size:12px;font-weight:600;color:var(--accent)}

/* 인쇄(PDF) */
@media print{
  @page{margin:14mm}
  .no-print{display:none !important}
  body{background:#fff}
  .wrap{max-width:100%;padding:0}
  #out{gap:14px}
  .card,.summary,.indcard,.mapcard{box-shadow:none;break-inside:avoid}
  body.print-one #out .tabpanel > :not(.print-target){display:none !important}
  body.print-one .footer{display:none !important}
}

@media(max-width:820px){
  .sec2{grid-template-columns:1fr}
  .linkgrid{grid-template-columns:1fr}
}
@media(max-width:640px){
  .wrap{padding:40px 18px 72px}
  h1{font-size:32px}
  .feats{grid-template-columns:1fr}
  .indgrid{grid-template-columns:1fr}
  .row{grid-template-columns:108px 1fr 46px}
  .sigstrip{flex-direction:column;gap:8px}   /* 3열이 찌그러져 값이 잘리던 문제 */
  #map{height:340px}
  .searchbar{flex-wrap:wrap;gap:10px}
  input#addr{flex:1 0 100%;font-size:16px}   /* iOS 자동 확대(16px 미만) 방지 */
  .gobtn{width:100%}
}
</style></head><body><div class=wrap>

<div class="eyebrow no-print">City Analyzer · 도시쇠퇴 진단툴</div>
<h1 class=no-print>지역을 입력하면<br><span class=g>쇠퇴 진단이 자동으로 나옵니다.</span></h1>
<p class="lead no-print">주소만 넣으면 대상지의 인구·사업체·노후건축물 3대 쇠퇴진단지표와 상권·빈점포를 정부 실데이터로 즉시 진단합니다. 도시재생 활성화지역 지정 가능성을 한 화면에서 확인하세요.</p>

<div class="searchwrap no-print">
  <div class=searchbar>
    <svg class=sicon width=22 height=22 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><circle cx=11 cy=11 r=8></circle><path d="m21 21-4.3-4.3"></path></svg>
    <input id=addr placeholder="주소 또는 지역을 입력하세요 — 예: 부산광역시 기장군 기장읍 대라리 100" value="부산광역시 기장군 기장읍 대라리 100" onkeydown="if(event.key==='Enter')run()">
    <button id=go class=gobtn onclick=run()>진단</button>
  </div>
  <div class=searchmeta>
    <div class=radiobar id=radio></div>
    <span class=hint>새 시·군·구 첫 조회는 수 초 걸립니다 (같은 지역 재조회는 즉시)</span>
  </div>
</div>

<div class="quick no-print">
  <div class=qt>빠른 진입 — 사례 지역</div>
  <div class=qrow id=quick></div>
</div>

<div class="feats no-print" id=feats></div>

<div id=out></div>

<div class=footer>
  데이터 출처: 국토교통부 쇠퇴진단 등급(DceDgnssGradeService) · 소상공인시장진흥공단 상가정보(sdsc2) · VWorld 지오코딩 — 공공데이터포털.<br>
  법적 기준: 도시재생 활성화 및 지원에 관한 특별법 시행령 제17조(쇠퇴 진단 기준). 종합판정은 전국 상대등급 기반 잠정치이며 원본 증감률 연동 후 확정.
</div>

<script>
const out=document.getElementById('out');
let RADIUS=500, _map=null;
let _extR=0;   // 바깥 앱이 넘긴 반경 — 지도가 생긴 뒤 다시 셀 때도 이보다 작게 줄이지 않는다
let _drawMode=false, _polyPts=[], _polyLayer=null, _polyLine=null, _vtxLayer=null, _zoneCentroid=null, _zoneRadius=null;
// 진단 요청 일련번호. 조회가 수십 초 걸리는 API라, 먼저 보낸 요청의 응답이 늦게 도착해
// 나중에 조회한 지역의 화면을 덮어쓰는 사고가 실제로 난다(다른 지역 수치를 보게 됨).
// 항상 '가장 최근에 보낸 요청'의 응답만 렌더한다.
let _reqSeq=0, _abort=null;
function esc(s){return (s==null?'':(''+s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}

// 등급 색
const GC={A:'var(--gA)',B:'var(--gB)',C:'var(--gC)',D:'var(--gD)',E:'var(--gE)','–':'var(--n400)'};

// SVG 아이콘
const IC={
  search:'<svg width=20 height=20 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><circle cx=11 cy=11 r=8></circle><path d="m21 21-4.3-4.3"></path></svg>',
  pin:'<svg width=14 height=14 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"></path><circle cx=12 cy=10 r=3></circle></svg>',
  arrow:'<svg width=14 height=14 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M5 12h14"></path><path d="m12 5 7 7-7 7"></path></svg>',
  back:'<svg width=16 height=16 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="m12 19-7-7 7-7"></path><path d="M19 12H5"></path></svg>',
  bar:'<svg width=20 height=20 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M3 3v18h18"></path><rect x=7 y=10 width=3 height=7></rect><rect x=12 y=6 width=3 height=11></rect><rect x=17 y=13 width=3 height=4></rect></svg>',
  map:'<svg width=20 height=20 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M14.106 5.553a2 2 0 0 0 1.788 0l3.659-1.83A1 1 0 0 1 21 4.619v12.764a1 1 0 0 1-.553.894l-4.553 2.277a2 2 0 0 1-1.788 0l-4.212-2.106a2 2 0 0 0-1.788 0l-3.659 1.83A1 1 0 0 1 3 19.381V6.618a1 1 0 0 1 .553-.894l4.553-2.277a2 2 0 0 1 1.788 0Z"></path><path d="M15 5.764v15M9 3.236v15"></path></svg>',
  file:'<svg width=20 height=20 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"></path><path d="M14 2v4a2 2 0 0 0 2 2h4"></path></svg>',
  store:'<svg width=20 height=20 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="m2 7 4.41-4.41A2 2 0 0 1 7.83 2h8.34a2 2 0 0 1 1.42.59L22 7"></path><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"></path><path d="M2 7h20"></path><path d="M12 7v5"></path></svg>',
  grid:'<svg width=20 height=20 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><rect x=3 y=3 width=7 height=7></rect><rect x=14 y=3 width=7 height=7></rect><rect x=14 y=14 width=7 height=7></rect><rect x=3 y=14 width=7 height=7></rect></svg>',
  alert:'<svg width=24 height=24 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><path d="M12 9v4"></path><path d="M12 17h.01"></path></svg>',
  shield:'<svg width=24 height=24 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1Z"></path><path d="m9 12 2 2 4-4"></path></svg>',
  check:'<svg width=16 height=16 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2.5 stroke-linecap=round stroke-linejoin=round><path d="M20 6 9 17l-5-5"></path></svg>',
  x:'<svg width=16 height=16 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2.5 stroke-linecap=round stroke-linejoin=round><path d="M18 6 6 18"></path><path d="m6 6 12 12"></path></svg>',
  dl:'<svg width=16 height=16 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1=12 y1=15 x2=12 y2=3></line></svg>',
  ext:'<svg width=13 height=13 viewBox="0 0 24 24" fill=none stroke=currentColor stroke-width=2 stroke-linecap=round stroke-linejoin=round><path d="M15 3h6v6"></path><path d="M10 14 21 3"></path><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path></svg>'
};

// 반경 선택
const RADII=[500,1000,2000];
document.getElementById('radio').innerHTML=RADII.map(r=>
  '<button class="'+(r===RADIUS?'on':'')+'" data-r="'+r+'" onclick="setRadius('+r+')">반경 '+(r>=1000?(r/1000)+'km':r+'m')+'</button>'
).join('');
function setRadius(r){RADIUS=r;document.querySelectorAll('#radio button').forEach(b=>b.classList.toggle('on',+b.dataset.r===r));}

// 사례지역
const SAMPLES=[
  {a:'부산광역시 기장군 기장읍 대라리 100', n:'기장읍 대라리100', s:'부산 기장군'},
  {a:'부산광역시 해운대구 우동', n:'우동', s:'부산 해운대구'},
  {a:'경상남도 산청군 산청읍', n:'산청읍', s:'경남 산청군'},
  {a:'경상남도 합천군 합천읍', n:'합천읍', s:'경남 합천군'}
];
document.getElementById('quick').innerHTML=SAMPLES.map(x=>
  '<span class=qchip data-a="'+esc(x.a)+'" onclick="pick(this)">'+IC.pin+'<span class=qn>'+esc(x.n)+'</span><span class=qs>'+esc(x.s)+'</span>'+IC.arrow.replace('<svg','<svg class=qa')+'</span>'
).join('');
function pick(el){document.getElementById('addr').value=el.getAttribute('data-a');run();}

// 특징 카드
const FEATS=[
  {i:IC.bar,t:'3대 쇠퇴진단지표',b:'인구 변화·사업체 변화·노후 건축물을 전국 상대등급과 함께 자동 판정.'},
  {i:IC.store,t:'상권 + 빈점포 실측',b:'반경 영업 점포·업종 구성과 시점비교 폐업률을 함께 진단.'},
  {i:IC.file,t:'실데이터 · 응찰 자료',b:'정부 API 실데이터 기반. 도시재생 공모·기본계획 보고서에 즉시 활용.'}
];
document.getElementById('feats').innerHTML=FEATS.map(f=>
  '<div class=feat><span class=fi>'+f.i+'</span><h3>'+f.t+'</h3><p>'+f.b+'</p></div>'
).join('');

// 모든 진단 요청의 단일 창구. 새 요청이 들어오면 이전 요청은 중단하고, 늦게 도착한
// 옛 응답은 버린다. 이 가드가 없으면 "합천을 조회했는데 산청 수치가 보이는" 사고가 난다.
async function _diagnose(url, msg){
  const my=++_reqSeq;
  if(_abort){try{_abort.abort();}catch(e){}}
  const ac=(window.AbortController? new AbortController():null); _abort=ac;
  const btn=document.getElementById('go'); if(btn)btn.disabled=true;
  out.innerHTML='<div class="card"><div class=loading><div class=spin></div>'+esc(msg)+'</div></div>';
  out.scrollIntoView({behavior:'smooth',block:'start'});
  try{
    const r=await fetch(url, ac?{signal:ac.signal}:undefined);
    const d=await r.json();
    if(my!==_reqSeq) return null;               // 더 최신 요청이 있다 → 이 응답은 폐기
    if(d.error){out.innerHTML='<div class=err>'+esc(d.error)+'</div>'; return null;}
    render(d); return d;
  }catch(e){
    if(my!==_reqSeq || (e&&e.name==='AbortError')) return null;
    out.innerHTML='<div class=err>요청 실패: '+esc(e)+'</div>'; return null;
  }finally{
    if(my===_reqSeq && btn) btn.disabled=false;
  }
}

async function run(){
  const a=document.getElementById('addr').value.trim(); if(!a)return;
  clearDraw(false);   // 주소를 새로 조회하면 구역계 상태를 완전히 비운다(중심점·반경 잔상 제거)
  await _diagnose('/api/diagnose?address='+encodeURIComponent(a)+'&radius='+RADIUS,'정부 데이터를 불러오는 중…');
}

function reset(){out.innerHTML='';window.scrollTo({top:0,behavior:'smooth'});}
function printAll(){window.print();}
function printOne(el){
  if(!el)return;
  document.body.classList.add('print-one');
  el.classList.add('print-target');
  const done=()=>{document.body.classList.remove('print-one');el.classList.remove('print-target');window.removeEventListener('afterprint',done);};
  window.addEventListener('afterprint',done);
  window.print();
  setTimeout(done,1500);
}

function meanOf(arr){const vs=arr.map(g=>g.value).filter(v=>v!=null);
  if(!vs.length)return null;return Math.round(vs.reduce((a,c)=>a+c,0)/vs.length*10)/10;}

// 집계 범위 표기 — 구역계로 분석했으면 반경이 아니라 '구역계 내부'가 기준이다
function _radLabel(r){ r=r||500; return r>=1000?(r/1000)+'km':r+'m'; }
function scopeLabel(d){ return (d&&d.zone&&!d.zone.fallback)? '구역계 내부' : ('반경 '+_radLabel(d&&d.radius)); }

function gauge(g){ // 전국 상대등급 1~10 게이지
  let s='<div class=gauge><div class=gl2><span>전국 상대등급</span><span>1 ← → 10</span></div><div class=gtrack>';
  for(let i=1;i<=10;i++) s+='<div class="gseg'+(g!=null&&i<=g?' on':'')+'"></div>';
  s+='</div><div class=gcap>'+(g==null?'등급 미상':(g+' / 10 등급'))+'</div></div>';
  return s;
}

const DCOL=['#0f172a','#0d9488','#334155','#14b8a6','#64748b','#5eead4','#94a3b8'];
function donut(catObj,totalStores){
  let entries=Object.entries(catObj||{}).sort((a,b)=>b[1]-a[1]);
  if(!entries.length)return '';
  const sumAll=entries.reduce((a,c)=>a+c[1],0)||1;
  let top=entries.slice(0,6);
  const rest=entries.slice(6).reduce((a,c)=>a+c[1],0);
  if(rest>0)top=top.concat([['기타',rest]]);
  const R=52,C=2*Math.PI*R,cx=64,cy=64,sw=22;
  let off=0,segs='',leg='';
  top.forEach((c,i)=>{
    const frac=c[1]/sumAll,len=frac*C,col=DCOL[i%DCOL.length];
    segs+='<circle cx='+cx+' cy='+cy+' r='+R+' fill=none stroke="'+col+'" stroke-width='+sw+' stroke-dasharray="'+len+' '+(C-len)+'" stroke-dashoffset="'+(-off)+'" transform="rotate(-90 '+cx+' '+cy+')"></circle>';
    off+=len;
    leg+='<div class=li><span class=sw style="background:'+col+'"></span>'+esc(c[0])+'<span class=lv>'+Math.round(frac*100)+'%</span></div>';
  });
  const center=totalStores||sumAll;
  return '<svg width=128 height=128 viewBox="0 0 128 128" style="flex:0 0 auto">'+segs
    +'<text x=64 y=60 text-anchor=middle font-size=22 font-weight=700 fill="#171717">'+center+'</text>'
    +'<text x=64 y=79 text-anchor=middle font-size=10 fill="#737373">점포</text></svg>'
    +'<div class=donleg>'+leg+'</div>';
}

function meter(ind){
  if(ind.mode!=='실측' || ind.display_value==null) return '';
  var v=ind.display_value, dec=ind.is_decline;
  if(ind.direction==='legal_pop'){
    var lp=Math.max(0,Math.min(100,v)), lc=dec?'var(--gE)':'var(--gA)';
    return '<div class=meter><div class=mtrack><div class=mfill style="width:'+lp+'%;background:'+lc+'"></div><div class=mthr style="left:20%"></div></div><div class=mcap><span>0%</span><span class=mthrlab>법정 20%</span><span>100%</span></div></div>';
  }
  if(ind.direction==='old'){
    var pos=Math.max(0,Math.min(100,v)), col=dec?'var(--gE)':'var(--gA)';
    return '<div class=meter><div class=mtrack><div class=mfill style="width:'+pos+'%;background:'+col+'"></div><div class=mthr style="left:50%"></div></div><div class=mcap><span>0%</span><span class=mthrlab>법정 50%</span><span>100%</span></div></div>';
  }
  var cl=Math.max(-10,Math.min(10,v)), p=50+cl/10*50, left=Math.min(50,p), w=Math.abs(p-50), col2=v<0?'var(--gD)':'var(--gA)';
  return '<div class=meter><div class=mtrack><div class=mzero></div><div class=mdiv style="left:'+left+'%;width:'+w+'%;background:'+col2+'"></div></div><div class=mcap><span>감소</span><span class=mthrlab>0%</span><span>증가</span></div></div>';
}

// ── 분석 유형 탭 (구역계 공통입력 · 확장 골격) ──
function tabBar(active,d){
  var t=['쇠퇴분석','교통분석','토지분석','안전·범죄','종합분석'];
  var s='<div class="anatabs no-print">';
  for(var i=0;i<t.length;i++){ s+='<button class="anatab'+(i===active?' on':'')+(i>0?' soon':'')+'" onclick="showTab('+i+')">'+t[i]+(i>0?'<span class=soonbadge>준비중</span>':'')+'</button>'; }
  s+='</div>';
  // 공통 입력(구역계 또는 대상지)을 탭 위에 고정 표시 — 모든 분석이 같은 구역을 쓴다는 걸 드러낸다
  if(d){
    var scope = d.zone&&!d.zone.fallback
      ? ('구역계 '+d.zone.vertex_count+'각형 · '+d.zone.area_m2.toLocaleString()+' m²')
      : ('반경 '+_radLabel(d.radius));
    s+='<div class="anascope no-print"><span class=asi>'+IC.pin+'</span><b>공통 입력</b> '
      +esc(d.address||'')+' <span class=assep>·</span> '+esc(scope)
      +'<span class=asnote>아래 탭을 바꿔도 이 구역이 그대로 쓰입니다</span></div>';
  }
  return s;
}
function placeholderCard(i){ var M=[null,{t:'교통분석',d:'도로 위계(대로·중로·소로·이면도로), 골목 관통형/막다른형, 도로폭, 불법주차 대수, 주변 산단·대형차 통행량, 법적 검토 API',n:'로드맵 확장 ①'},{t:'토지분석',d:'국유지·구유지·사유지 구분, 소유주체(국토부·군) 확인, 주차장 조성 가능 필지 도출·면수 산정',n:'로드맵 확장 ②'},{t:'안전·범죄 분석',d:'범죄율, 생활안전지도 안전등급, 교통사고 다발지점 — CPTED(범죄예방 환경설계) 사업 근거',n:'로드맵 확장 ③'},{t:'종합분석',d:'쇠퇴·교통·토지·안전 종합 → 인사이트 → 아이템(자사 제안서 학습) → 지도 접점 → 마스터플랜',n:'로드맵 최종 · 올해 목표'}][i]; return '<div class="card soonpanel"><div class=soonhead><span class=soonic>'+IC.grid+'</span><div><div class=soontitle>'+esc(M.t)+'</div><div class=soonsub>'+esc(M.n)+' · 준비 중</div></div></div><div class=soondesc><b>예정 항목</b><br>'+esc(M.d)+'</div><div class=soonnote>구역계 입력값을 그대로 공유해, 같은 구역에 이 분석을 추가하는 방식으로 확장됩니다 (별도 대시보드가 아니라 탭).</div></div>'; }
// 탭 전환은 표시/숨김만 한다. 예전엔 out.innerHTML을 갈아끼워서 ①준비중 탭을 누르면 진단 결과가
// 통째로 날아가고 ②돌아올 때 render()가 다시 돌아 /api/grades·/api/trend를 또 호출했다.
function showTab(i){
  for(var k=0;k<5;k++){ var p=document.getElementById('panel'+k); if(p) p.style.display=(k===i)?'':'none'; }
  var bs=document.querySelectorAll('.anatab');
  for(var k=0;k<bs.length;k++) bs[k].classList.toggle('on', k===i);
  var o=document.getElementById('out'); if(o) o.scrollIntoView({behavior:'smooth',block:'start'});
}

// 연도별 실측 추이 영역 차트 (KOSIS 등 실데이터) — 목업 스타일
function trendChart(series, opts){
  if(!series || series.length<2) return '';
  opts=opts||{}; var col=opts.color||'#0f172a', unit=opts.unit||'';
  var W=320,H=118,padT=8,padB=4,padL=2,padR=2;
  var vals=series.map(function(p){return p.value;});
  var min=Math.min.apply(null,vals), max=Math.max.apply(null,vals);
  if(min===max){min=min-Math.max(1,Math.abs(min)*0.02);max=max+Math.max(1,Math.abs(max)*0.02);}
  var span=max-min, n=series.length;
  var X=function(i){return padL+(i/(n-1))*(W-padL-padR);};
  var Y=function(v){return padT+(1-(v-min)/span)*(H-padT-padB);};
  var pts=series.map(function(p,i){return X(i).toFixed(1)+','+Y(p.value).toFixed(1);});
  var line='M'+pts.join(' L');
  var area=line+' L'+X(n-1).toFixed(1)+','+H+' L'+X(0).toFixed(1)+','+H+' Z';
  var gid='tg'+Math.floor(Math.random()*1e6);
  function fmt(v){ if(unit==='명'||unit==='개') return Math.round(v).toLocaleString(); return (Math.round(v*10)/10)+''; }
  var last=series[n-1], first=series[0];
  var svg='<svg viewBox="0 0 '+W+' '+H+'" width="100%" height="'+H+'" preserveAspectRatio="none">'
    +'<defs><linearGradient id="'+gid+'" x1=0 y1=0 x2=0 y2=1><stop offset=0 stop-color="'+col+'" stop-opacity="0.18"/><stop offset=1 stop-color="'+col+'" stop-opacity="0"/></linearGradient></defs>'
    +'<path d="'+area+'" fill="url(#'+gid+')"/>'
    +'<path d="'+line+'" fill=none stroke="'+col+'" stroke-width=2 stroke-linejoin=round stroke-linecap=round vector-effect=non-scaling-stroke/>'
    +'<circle cx="'+X(n-1).toFixed(1)+'" cy="'+Y(last.value).toFixed(1)+'" r=3 fill="'+col+'"/></svg>';
  return '<div class=trendwrap><div class=tcyax><span>'+fmt(max)+'</span><span>'+fmt(min)+'</span></div>'
    +'<div class=tcplot>'+svg+'</div></div>'
    +'<div class=tcxax><span>'+first.year+'</span><span>'+last.year+'</span></div>';
}
// 상세 등급(40개) 지연 로드 — 첫 화면 응답에서 분리해 정부 API 왕복을 화면 뒤로 넘긴다
function gradeSections(secs){
  const order=['인구사회','산업경제','물리환경'];
  if(!secs||!Object.keys(secs).length) return '<div class=cnote>등급 데이터를 불러오지 못했습니다.</div>';
  let s='';
  for(const sec of order){
    if(!secs[sec])continue;
    const m=meanOf(secs[sec]);
    s+='<div class=sector><div class=st>'+sec+'부문 <span class=c>'+secs[sec].length+'개 지표</span><span class=mean>평균 '+(m==null?'–':m)+'<span style="color:var(--n400);font-weight:400;font-size:11px"> /10</span></span></div><div class=rows>';
    for(const g of secs[sec]){
      const val=(g.value==null?0:g.value);
      s+='<div class=row><div class=rn title="'+esc(g.name)+'">'+esc(g.name)+'</div><div class=bar><div class="barf soft" style="width:'+(val*10)+'%"></div></div><div class=rv>'+(g.value==null?'–':g.value)+'<span class=u>/10</span></div></div>';
    }
    s+='</div></div>';
  }
  return s||'<div class=cnote>등급 데이터를 불러오지 못했습니다.</div>';
}
async function loadGrades(d){
  if(!d||!d.sigungu_code) return;
  const my=_reqSeq;
  try{
    const r=await fetch('/api/grades?code='+encodeURIComponent(d.grade_code||d.sigungu_code)+'&year='+encodeURIComponent(d.grade_year||''));
    const t=await r.json();
    if(my!==_reqSeq) return;                    // 그 사이 다른 지역을 조회했으면 버린다
    const b=document.getElementById('gradedetail'); if(!b) return;
    if(t.error){ b.innerHTML='<div class=cnote>'+esc(t.error)+'</div>'; return; }
    b.innerHTML=gradeSections(t.grades_by_sector);
    const meta=document.getElementById('gdmeta');
    if(meta&&t.grade_count) meta.textContent=(d.grade_area||'')+' · '+(d.grade_year||'')+' · '+t.grade_count+'개';
  }catch(e){
    const b=document.getElementById('gradedetail');
    if(b) b.innerHTML='<div class=cnote>상세 등급을 불러오지 못했습니다.</div>';
  }
}

async function loadTrends(d){
  if(!d || !d.sigungu_code) return;
  try{
    var r=await fetch('/api/trend?code='+encodeURIComponent(d.trend_code||d.sigungu_code));
    var t=await r.json(); if(!t || t.error) return;
    var map={POP:{s:t.population,color:'#0f172a',unit:'명',title:'인구 추이'},
             BIZ:{s:t.business,color:'#334155',unit:'개',title:'사업체 추이'},
             BLDG:{s:t.old_building,color:'#dc2626',unit:'%',title:'노후건축물 추이'}};
    for(var code in map){
      var box=document.getElementById('trend_'+code); if(!box)continue;
      var m=map[code];
      if(m.s && m.s.length>=2){
        var chg=m.s[m.s.length-1].value-m.s[0].value;
        var pct=m.s[0].value?Math.round(chg/m.s[0].value*1000)/10:0;
        var badge=(m.unit==='명'||m.unit==='개')?((pct>=0?'+':'')+pct+'%'):'';
        box.innerHTML='<div class=ttitle>'+m.title+' <span>· '+m.s[0].year+'~'+m.s[m.s.length-1].year+' 실측</span>'+(badge?'<b style="color:'+(pct<0?'var(--gE)':'var(--gA)')+'">'+badge+'</b>':'')+'</div>'+trendChart(m.s,{color:m.color,unit:m.unit});
      }
    }
  }catch(e){}
}

// 종합 핵심 진단(하단 대형 요약) — 호진행 요청: 진단 요약을 크게, 밑에 배치
function coreSummary(d){
  var dg=d.diagnosis; if(!dg) return '';
  var bd=d.building;
  function pinI(code){ return dg.indicators.filter(function(i){return i.code===code;})[0]; }
  var pop=pinI('POP'), biz=pinI('BIZ'), bld=pinI('BLDG');
  var bad=dg.is_declining;
  var badge='<span class=cbadge style="background:'+GC[dg.overall_grade]+'">종합 '+esc(dg.overall_grade)+'등급<span class=cl>'+esc(dg.overall_label)+'</span></span>';
  function cell(ind){ if(!ind)return ''; var dv=(ind.display_value==null?'–':ind.display_value)+(ind.mode==='실측'?esc(ind.display_unit||''):''); var col=ind.is_decline?'var(--gE)':'var(--gA)'; return '<div class=cscell><div class=csk>'+esc(ind.label)+'</div><div class=csv style="color:'+col+'">'+dv+'</div><div class=css style="color:'+col+'">'+esc(ind.status)+'</div></div>'; }
  var cells='<div class=csgrid>'+cell(pop)+cell(biz)+cell(bld)+'</div>';
  var seg=[];
  if(bld&&bld.display_value!=null) seg.push('노후건축물 비율 <b>'+bld.display_value+'%</b>'+(bld.mode==='실측'&&bld.is_decline?' (법정 50% 충족)':''));
  if(pop&&pop.display_value!=null){
    seg.push(pop.direction==='legal_pop'
      ? ('인구 30년 최대 대비 <b>'+pop.display_value+'%</b> 감소'+(pop.is_decline?' (법정 충족)':''))
      : ('인구 '+(pop.is_decline?'감소':'유지·증가')+' <b>'+pop.display_value+(pop.mode==='실측'?(pop.display_unit||''):'')+'</b>'));
  }
  if(biz&&biz.display_value!=null) seg.push('사업체 '+(biz.is_decline?'감소':'유지·증가')+' <b>'+biz.display_value+(biz.mode==='실측'?(biz.display_unit||''):'')+'</b>');
  var bldSeg='';
  if(bd&&bd.approved_year){ var age=new Date().getFullYear()-bd.approved_year; bldSeg=' 대상 건물은 사용승인 <b>'+bd.approved_year+'년</b>(노후 '+age+'년, '+esc(bd.purpose||'용도 미상')+')입니다.'; }
  var cnt = dg.legal_declining
    ? ('3대 기준 중 <b>'+dg.legal_met+'개</b>가 법정 직접판정으로 충족되어 <b>법정 쇠퇴지역 요건</b>에 해당하며')
    : ('법정 직접판정 충족 <b>'+(dg.legal_met||0)+'개</b> · 쇠퇴 신호 <b>'+dg.decline_count+'개</b>로');
  var lead='<div class=clead><b>'+esc(d.sigungu||'')+' '+esc(d.emd||'')+'</b> 일대는 '+esc(d.grade_year)+'년 기준 '+(seg.length?seg.join(', '):'주요 지표')+'로 나타났습니다. '+cnt+', 종합 <b>'+esc(dg.overall_grade)+'등급('+esc(dg.overall_label)+')</b>으로 진단됩니다.'+bldSeg+'</div>';
  var next;
  if(dg.legal_declining){ next='<div class=cnext><b>다음 단계</b> — 「도시재생 활성화 및 지원에 관한 특별법 시행령」 제17조의 3개 기준 중 2개 이상을 직접 판정으로 충족해 활성화지역 지정 검토 대상에 해당합니다. 이 진단을 근거로 ① 대상지 컨셉·비전 도출, ② 잠재력 지표(자산·접근성·생활편의) 분석, ③ 교통·토지·안전 확장 분석을 같은 구역계에 얹어 종합 마스터플랜으로 발전시킬 수 있습니다.</div>'; }
  else { next='<div class=cnext><b>다음 단계</b> — 정량 쇠퇴 신호는 크지 않으나 개별 지표가 낮은 항목은 선제 관리 대상입니다. 상권·빈점포 추이와 함께 대상지 컨셉을 도출하고, 필요 시 교통·토지·안전 확장 분석을 같은 구역계에 추가하세요.</div>'; }
  return '<div class="coresum"><div class=ch><span class=cic>'+IC.grid+'</span><span class=ct>종합 핵심 진단</span>'+badge+'</div>'+lead+cells+next+'</div>';
}

function render(d){
  const dg=d.diagnosis, c=d.commercial, v=d.vacancy;
  let h=''; window._lastD=d; h+=tabBar(0,d)+'<div id=panel0 class=tabpanel>';

  // 툴바(뒤로 + 전체 PDF)
  h+='<div class="toolbar no-print"><div class=backrow onclick="reset()">'+IC.back+'다른 지역 진단</div>'
    +'<button class="pdfbtn solid" onclick="printAll()">'+IC.dl+' PDF 보고서 저장</button></div>';

  // 등급표를 다른 코드(시 단위·옛 시군구 코드)로 받았으면 밝힌다 — 구 화면에 시 값이 섞인 것을 숨기지 않게(12/20)
  if(d.grade_note){
    h+='<div class="card" style="border-color:var(--gC);background:#fffbeb"><div style="display:flex;gap:10px;align-items:flex-start">'
      +'<span style="color:var(--gD)">'+IC.alert+'</span><div><div style="font-weight:700;font-size:15px">등급 기준 지역 안내</div>'
      +'<div class=cnote style="margin-top:4px">'+esc(d.grade_note)+'</div></div></div></div>';
  }
  // 기준연도 자동 후퇴 안내 — 조용히 연도를 바꾸면 안 되므로 반드시 화면에 밝힌다
  if(d.year_note){
    h+='<div class="card" style="border-color:var(--gC);background:#fffbeb"><div style="display:flex;gap:10px;align-items:flex-start">'
      +'<span style="color:var(--gD)">'+IC.alert+'</span><div><div style="font-weight:700;font-size:15px">기준연도 '+esc(d.year_requested)+' → '+esc(d.grade_year)+' 자동 조정</div>'
      +'<div class=cnote style="margin-top:4px">'+esc(d.year_note)+'</div></div></div></div>';
  }

  // 등급 데이터 미제공 안내(예: 울산 일부)
  if(!dg && d.no_grade){
    h+='<div class="card" style="border-color:var(--gC);background:#fffbeb"><div style="display:flex;gap:10px;align-items:flex-start">'
      +'<span style="color:var(--gD)">'+IC.alert+'</span><div><div style="font-weight:700;font-size:15px">쇠퇴진단 등급 데이터 미제공 지역</div>'
      +'<div class=cnote style="margin-top:4px">'+esc(d.grade_area||d.sigungu||'이 지역')+'은(는) 국토부 쇠퇴진단 등급 API에 데이터가 없습니다(일부 시·군·구 한계). '
      +'대신 아래 <strong>상권·빈점포·지도</strong>는 실데이터로 정상 진단됩니다.</div></div></div></div>';
  }

  // 종합판정
  if(dg){
    const bad=dg.is_declining;
    h+='<section class=psec><div class="summary '+(bad?'bad':'good')+'"><div class=row>'
      +'<div class=ibox>'+(bad?IC.alert:IC.shield)+'</div>'
      +'<div class=mid><div class=rt><h2>'+esc(d.sigungu||'')+' '+esc(d.emd||'')+'</h2>'
      +'<span class=sub>기준연도 '+esc(d.grade_year)+' · <span class=live>실데이터</span> · '+esc(d.address)+'</span></div>'
      +'<div class=verdict>';
    if(dg.legal_declining){
      h+='<span class=vkey>법정 쇠퇴지역 요건 충족</span><span class=vsub>— 3대 기준 중 <strong>'+dg.legal_met+'개</strong> 법정 직접판정 충족 (2개 이상 → 활성화지역 지정 검토 대상)</span>';
    }else if(bad){
      var _sig=dg.decline_count-(dg.legal_met||0);
      h+='<span class=vkey>쇠퇴 신호 우세</span><span class=vsub>— 법정 확정 <strong>'+(dg.legal_met||0)+'개</strong>'+(_sig>0?(' · 추가 쇠퇴 신호 '+_sig+'개'):'')+' (법정 요건 2개에는 미달)</span>';
    }else{
      h+='<span class=vkey>정상 범위</span><span class=vsub>— 법정 확정 '+(dg.legal_met||0)+'개 · 쇠퇴 신호 '+dg.decline_count+'개 (쇠퇴 기준 미달)</span>';
    }
    h+='</div></div>'
      +'<div class=gradebadge style="background:'+GC[dg.overall_grade]+'">종합 '+esc(dg.overall_grade)+'등급<span class=gl>'+esc(dg.overall_label)+'</span></div>'
      +'</div>';
    if(d.tags&&d.tags.length){h+='<div class=tags>'+d.tags.map(t=>'<span class="tag '+esc(t[1])+'">'+esc(t[0])+'</span>').join('')+'</div>';}
    h+='</div>';

    // 3대 지표
    h+='<div class=sigstrip>'+dg.indicators.map(function(si){var sd=si.is_decline;return '<div class=sigchip><span class=sdot style="background:'+(sd?'var(--gE)':'var(--gA)')+'"></span><span class=slab>'+esc(si.label)+'</span><b class=sval>'+(si.display_value==null?'–':si.display_value)+esc(si.display_unit||'')+'</b></div>';}).join('')+'</div>';
    h+='<div class=indgrid>';
    for(const ind of dg.indicators){
      const dec=ind.is_decline, real=(ind.mode==='실측');
      const dv=(ind.display_value==null?'–':ind.display_value), du=(ind.display_unit||'');
      const ctLabel = real ? (ind.verdict_label || (dec?'쇠퇴 신호':'양호')) : (dec?'쇠퇴 우세(잠정)':'양호 우세(잠정)');
      h+='<div class=indcard><div class=ih><div><div class=il>'+esc(ind.label)+'</div><div class=iy title="'+esc(ind.source_name)+'">기준 '+esc(d.grade_year)+'년 · '+esc(ind.source_name)+'</div></div>'
        +'<span class=pill style="background:'+GC[ind.letter]+'">'+esc(ind.letter)+' · '+esc(ind.status)+'</span></div>'
        +'<div class=big><span class=bigv>'+dv+'</span><span class=bigu>'+esc(du)+'</span></div>'+meter(ind)
        +'<div class="critbox '+(dec?'bad':'good')+'"><span class=ci style="color:'+(dec?'var(--red600)':'var(--em600)')+'">'+(dec?IC.check:IC.x)+'</span>'
        +'<div><div class=ct>'+ctLabel+'</div><div class=cd>'+esc(ind.criterion)+'</div></div></div>'
        +(real?'<div class=srcnote>'+IC.check.replace(/width=16 height=16/,'width=13 height=13')+' 쇠퇴진단 실측지표 기반</div>':gauge(ind.grade))
        +'<div class=trendbox id="trend_'+ind.code+'"></div>'
        +'</div>';
    }
    h+='</div>';
    h+='<div class="no-print" style="display:flex;justify-content:flex-end"><button class=pdfmini onclick="printOne(this.closest(\'.psec\'))">'+IC.dl+' 이 진단 PDF</button></div>';
    h+='</section>';
  }

  // 진단 요약 · 종합 분석 (지도 위 전폭 전용 칸) — Andy 요청
  h+='<div class="card memo memofull"><div class=h3 style="margin:0 0 12px">진단 요약 · 종합 분석</div>';
  if(dg){
    const mpop=dg.indicators.filter(function(i){return i.code==='POP';})[0];
    const mbiz=dg.indicators.filter(function(i){return i.code==='BIZ';})[0];
    const mbld=dg.indicators.filter(function(i){return i.code==='BLDG';})[0];
    const vtxt=function(ind){ if(!ind)return '–'; return (ind.display_value==null?'–':ind.display_value)+esc(ind.display_unit||'')+' · '+esc(ind.status); };
    h+='<p><strong>'+esc(d.sigungu||'')+' '+esc(d.emd||'')+'</strong> 일대는 '+esc(d.grade_year)+'년 기준연도 데이터로 분석한 결과, 3대 쇠퇴진단지표 중 <strong class="'+(dg.is_declining?'bad':'good')+'">'+dg.decline_count+'개</strong>에서 쇠퇴 '+(dg.real_used?'신호':'우세')+'가 확인되어 종합 <strong>'+esc(dg.overall_grade)+'등급('+esc(dg.overall_label)+')</strong>으로 진단됩니다.</p>';
    h+='<p style="margin-top:12px"><strong>① 인구 변화</strong> '+vtxt(mpop)+' — '+(mpop&&mpop.is_decline?'감소 방향으로 정주 인구 기반이 약화되고 있습니다.':'뚜렷한 감소는 확인되지 않았습니다.')+' <strong>② 사업체 변화</strong> '+vtxt(mbiz)+' — '+(mbiz&&mbiz.is_decline?'고용·상권 기반의 경제활동 축소 신호입니다.':'경제활동 기반은 유지 수준입니다.')+' <strong>③ 노후 건축물</strong> '+vtxt(mbld)+' — 법정 기준(준공 20년↑ 비율 50%↑) '+(mbld&&mbld.is_decline?'<span class=bad>충족</span>으로 물리적 노후가 심화되어 직접 판정이 가능합니다.':'미충족으로 물리환경 노후는 아직 임계 이하입니다.')+'</p>';
    const ts=(c&&c.total_stores)||0;
    const topcat=Object.entries((c&&c.by_major_category)||{}).sort(function(a,b){return b[1]-a[1];})[0];
    h+='<p style="margin-top:12px"><strong>상권 현황</strong> — '+esc(scopeLabel(d))+' 영업 점포 '+ts+'개'+(topcat?', 최다 업종 '+esc(topcat[0])+'('+topcat[1]+'개)':'')+'. '+(ts>=400?'상권이 밀집돼 유동·소비 기반이 상대적으로 두텁습니다.':(ts>=150?'상권 규모는 보통 수준입니다.':(ts>0?'상권이 희소해 자족 기능이 약합니다.':'반경 내 상권 데이터가 확인되지 않습니다.')))+'</p>';
    if(v&&v.has_prev){ h+='<p style="margin-top:12px"><strong>빈 점포·폐업</strong> — '+esc(v.t0_date)+' → '+esc(v.t1_date)+' 사이 폐업 추정 '+v.closed+'개 · 신규 '+v.opened+'개 · 폐업률 '+v.closure_rate_pct+'%.'+(v.gonga!=null?' 주거 공가율(빈집) 등급 '+v.gonga+'/10.':'')+'</p>'; }
    else if(v){ h+='<p style="margin-top:12px"><strong>빈 점포·폐업</strong> — 기준 스냅샷 저장('+esc(v.base_date)+' · '+v.base_count+'개). 상가정보 분기 갱신 후 재실행 시 폐업·순증감이 자동 산출됩니다.'+(v.gonga!=null?' 주거 공가율(빈집) 등급 '+v.gonga+'/10.':'')+'</p>'; }
    if(d.building&&d.building.approved_year){ const age=new Date().getFullYear()-d.building.approved_year; h+='<p style="margin-top:12px"><strong>대상 건물(건축물대장)</strong> — 사용승인 '+d.building.approved_year+'년(노후 '+age+'년)'+(d.building.purpose?' · 주용도 '+esc(d.building.purpose):'')+(d.building.floors_up!=null?' · 지상 '+d.building.floors_up+'층':'')+'. '+(age>=30?'준공 30년 이상 노후건축물로 법정 노후 요건에 직접 해당합니다.':'')+'</p>'; }
    if(dg.is_declining){ h+='<p style="margin-top:14px;color:var(--n600)"><strong>다음 단계</strong> — 2개 이상 쇠퇴 신호로 「도시재생 활성화 및 지원에 관한 특별법」상 활성화지역 지정 검토 대상에 해당할 수 있습니다. 권장 절차: ① 잠재력 지표(자산·접근성·생활편의) 분석, ② 주민의견 수렴, ③ 도시재생전략계획 수립, ④ 대상지 컨셉·비전 도출.</p>'; }
    else { h+='<p style="margin-top:14px;color:var(--n600)"><strong>다음 단계</strong> — 정량 쇠퇴 신호는 기준 미달이나, 개별 지표가 낮은 항목(노후·고령화 등)은 선제 관리가 필요합니다. 상권·빈점포 추이와 병행 모니터링을 권장합니다.</p>'; }
    h+='<p class=note>'+esc(dg.basis_note)+'</p>';
  } else { h+='<p class=note>이 지역의 쇠퇴등급 데이터를 불러오지 못했습니다. (상권·지도·건축물대장은 아래에서 확인)</p>'; }
  h+='</div>';

  // 지역 위치 지도 (전폭·확대)
  h+='<div><div class=h3>지역 위치 <span style="font-weight:400;color:var(--n400);font-size:12px">· 클릭=그 지점 재진단 · 구역계 그리기=다각형 분석 · 우측 상단 위성전환</span></div><div class=zonebar><button class=zbtn id=btnDraw onclick="startDraw()">구역계 그리기</button><button class=zbtn id=btnUndo onclick="undoVertex()" style="display:none">← 마지막 점 취소</button><button class="zbtn solid" id=btnFinish onclick="finishDraw()" style="display:none">완료(더블클릭)</button><button class="zbtn solid" id=btnAnalyze onclick="analyzeZone()" style="display:none">이 구역계로 분석</button><button class=zbtn id=btnClear onclick="clearDraw()">초기화</button><select id=zoneSel class=zsel onchange="loadZone(this.value)"><option value="">저장된 구역계…</option></select><button class=zbtn id=btnSave onclick="saveZone()" style="display:none">저장</button><button class=zbtn id=btnExport onclick="exportZones()">내보내기</button><label class="zbtn zfile">가져오기<input type=file accept="application/json,.json" onchange="importZones(this)"></label></div><div class=drawstat id=drawstat></div><div class=drawinfo id=drawinfo></div><div class=mapcard><div id=map></div></div></div>';

  // 현장 로드뷰 (확대)
  h+='<div><div class=h3 style="margin-top:0">현장 로드뷰 <span style="font-weight:400;color:var(--n400);font-size:12px">· 대상지 좌표 자동 삽입</span></div>'
    +'<div class=mapcard><div id=road style="height:460px;border-radius:12px;overflow:hidden;background:#f1f5f9;display:flex;align-items:center;justify-content:center;color:var(--n400);font-size:13px">로드뷰 불러오는 중…</div></div></div>';

  // 종합 핵심 진단 (현장 로드뷰 아래) — Andy 요청 위치
  h+=coreSummary(d);

  // 상권 현황
  h+='<div class=card><div class=chead><div class=ct2><span class=ci2>'+IC.store+'</span>상권 현황</div><div style="display:flex;align-items:center;gap:8px"><span class=cn>'+esc(scopeLabel(d))+'</span><button class="pdfmini no-print" onclick="printOne(this.closest(\'.card\'))">'+IC.dl+' PDF</button></div></div>';
  if(d.zone){
    const z=d.zone, pyeong=Math.round(z.area_m2/3.3058).toLocaleString();
    const head='꼭짓점 '+z.vertex_count+'개 · 면적 '+z.area_m2.toLocaleString()+' m²('+pyeong+'평)';
    if(z.fallback){
      h+='<div class="zonesum warnfb"><b>⚠ 구역계 내부 집계 실패 — 반경 집계로 대체</b><br>'+head
        +' · 점포 좌표를 읽지 못해(상가 API 응답 필드 변경 가능) 조회반경 '+_radLabel(z.search_radius)+' 내 '+z.stores_in_radius+'개를 그대로 집계했습니다. 아래 수치는 구역 내부가 아니라 반경 기준입니다.</div>';
    }else{
      h+='<div class=zonesum><b>구역계 내부 집계</b> — '+head
        +' · 조회반경 '+_radLabel(z.search_radius)+' 내 '+z.stores_in_radius+'개 중 <b>구역 내부 '+z.stores_in_zone+'개</b>만 집계'
        +(z.no_coord?' · 좌표 없어 제외 '+z.no_coord+'개':'')+'</div>';
    }
  }
  const cats=Object.entries(c.by_major_category||{}).sort((a,b)=>b[1]-a[1]).slice(0,10);
  const cmax=cats.length?Math.max.apply(null,cats.map(x=>x[1])):1;
  if(cats.length){
    h+='<div class=donutwrap>'+donut(c.by_major_category,c.total_stores)+'</div>';
    h+='<div class=stats style="margin-bottom:18px"><div class=stat><div class=sv>'+(c.total_stores||0)+'</div><div class=sk>영업 점포</div></div>'
      +'<div class=stat><div class=sv>'+cats.length+'</div><div class=sk>업종 대분류</div></div></div>';
    h+='<div class=rows>';
    for(const [k,val] of cats){
      const w=Math.max(4,Math.round(val/cmax*100));
      h+='<div class=row><div class=rn>'+esc(k)+'</div><div class=bar><div class=barf style="width:'+w+'%"></div></div><div class=rv>'+val+'</div></div>';
    }
    h+='</div>';
  }else{h+='<div class=cnote>반경 내 영업 점포 데이터가 없습니다.</div>';}
  h+='<div class=cnote>빈 점포·공실은 상가정보 API에 직접 제공되지 않아, 시점 비교(분기 스냅샷 차분)로 폐업·순증감을 추정합니다.</div></div>';

  // 빈점포
  h+='<div class=card><div class=chead><div class=ct2><span class=ci2>'+IC.store+'</span>빈 점포 · 공실</div><button class="pdfmini no-print" onclick="printOne(this.closest(\'.card\'))">'+IC.dl+' PDF</button></div>';
  if(v.has_prev){
    h+='<div class=cnote style="margin-top:0;margin-bottom:14px">기간 '+esc(v.t0_date)+' → '+esc(v.t1_date)+'</div>'
      +'<div class=stats><div class=stat><div class=sv>'+v.closed+'</div><div class=sk>폐업 추정</div></div>'
      +'<div class=stat><div class=sv>'+v.opened+'</div><div class=sk>신규</div></div>'
      +'<div class=stat><div class=sv>'+v.closure_rate_pct+'%</div><div class=sk>폐업률</div></div></div>';
  }else{
    h+='<div class=cnote style="margin-top:0">기준 스냅샷을 저장했습니다 ('+esc(v.base_date)+' · '+v.base_count+'개). 상가정보가 분기 갱신되면 재실행 시 폐업·공실 순증감이 자동 산출됩니다.</div>';
  }
  if(v.gonga!=null)h+='<div style="margin-top:16px"><span class=badge>공가율(빈집) 등급 '+v.gonga+' / 10</span><div class=cnote>※ 주거 빈집 지표로, 상업 공실과는 구분됩니다.</div></div>';
  h+='</div>';

  // 3부문 상세 등급 — 진단 응답을 붙잡지 않도록 화면을 먼저 그리고 /api/grades로 따로 채운다
  h+='<div class=card><div class=chead><div class=ct2><span class=ci2>'+IC.grid+'</span>쇠퇴진단 지표 상세</div><div style="display:flex;align-items:center;gap:8px"><span class=cn id=gdmeta>'+esc(d.grade_area||'')+' · '+esc(d.grade_year)+'</span><button class="pdfmini no-print" onclick="printOne(this.closest(\'.card\'))">'+IC.dl+' PDF</button></div></div>'
    +'<div id=gradedetail><div class=loading><div class=spin></div>상세 등급 지표를 불러오는 중…</div></div>'
    +'<div class=disc>등급값(1~10)은 전국 대비 상대 위치입니다. 지표별로 높음/낮음의 의미가 달라, 종합판정은 증감률↑=양호·노후율↑=쇠퇴 해석을 적용한 잠정치이며 공식 범례 확정 후 보강합니다.</div></div>';

  // 건축물대장 표제부(자동 연동)
  const bd=d.building;
  if(bd){
    const cy=new Date().getFullYear();
    const age=(bd.approved_year? cy-bd.approved_year : null);
    const old=(age!=null && age>=30);
    h+='<div class=card><div class=chead><div class=ct2><span class=ci2>'+IC.grid+'</span>건축물대장 · 표제부</div><span class=cn>대상지 자동 연동</span></div>';
    h+='<div class=stats>'
      +'<div class=stat><div class=sv>'+(bd.approved_year||'–')+'</div><div class=sk>사용승인</div></div>'
      +'<div class=stat><div class="sv '+(old?'bad':'')+'">'+(age!=null?age+'년':'–')+'</div><div class=sk>노후연수</div></div>'
      +'<div class=stat><div class=sv>'+(bd.floors_up!=null?bd.floors_up+'F':'–')+'</div><div class=sk>지상층수</div></div></div>';
    h+='<div class=rows>'
      +'<div class=row><div class=rn>주용도</div><div style="margin-left:auto;font-weight:500;font-size:13px">'+esc(bd.purpose||'–')+'</div></div>'
      +'<div class=row><div class=rn>주구조</div><div style="margin-left:auto;font-weight:500;font-size:13px">'+esc(bd.structure||'–')+'</div></div>'
      +'<div class=row><div class=rn>건폐율 / 용적률</div><div style="margin-left:auto;font-weight:500;font-size:13px">'+(bd.bc_rat!=null?bd.bc_rat+'%':'–')+' / '+(bd.vl_rat!=null?bd.vl_rat+'%':'–')+'</div></div>'
      +'<div class=row><div class=rn>연면적</div><div style="margin-left:auto;font-weight:500;font-size:13px">'+(bd.tot_area!=null?bd.tot_area.toLocaleString()+' ㎡':'–')+'</div></div>'
      +'</div>';
    if(old)h+='<div class=badge style="margin-top:12px;background:#fef2f2;color:#b91c1c">노후건축물(30년↑) — 법정 노후건축물 비율 기준 관련</div>';
    h+='<div class=cnote>국토교통부 건축HUB 건축물대장 표제부 실측. 해당 지번의 대표 동(연면적 최대) 기준이며, 필지 내 여러 동이 있으면 동별 편차가 있을 수 있습니다.</div></div>';
  }

  // 현장·행정 자료 딥링크
  const eu='https://www.eum.go.kr/web/ar/lu/luLandDet.jsp';
  const vw='https://map.vworld.kr/map/maps.do#'+d.lat+','+d.lon+',18';
  const kk='https://map.kakao.com/link/roadview/'+d.lat+','+d.lon;
  const nv='https://map.naver.com/p?c='+d.lon+','+d.lat+',18,0,0,0,dh';
  h+='<div class=card><div class=chead><div class=ct2><span class=ci2>'+IC.map+'</span>현장·행정 자료</div><span class=cn>대상지 좌표 연동</span></div>'
    +'<div class=linkgrid>'
    +'<a class=linkc target=_blank rel=noopener href="'+eu+'"><div class=lt>토지이음</div><div class=ld>토지이용계획·지역지구·행위제한 확인 (주소 검색)</div><div class=lg>바로가기 '+IC.ext+'</div></a>'
    +'<a class=linkc target=_blank rel=noopener href="'+vw+'"><div class=lt>브이월드 지도</div><div class=ld>지적도·항공영상·3D·건물정보 열람</div><div class=lg>대상지 열기 '+IC.ext+'</div></a>'
    +'<a class=linkc target=_blank rel=noopener href="'+kk+'"><div class=lt>카카오 로드뷰</div><div class=ld>현장 로드뷰·거리 이미지 (네이버 지도도 지원)</div><div class=lg>로드뷰 열기 '+IC.ext+'</div></a>'
    +'</div><div class=cnote>토지이음은 좌표 직접 이동을 지원하지 않아 주소로 검색하세요. 브이월드·로드뷰는 대상지 좌표로 바로 이동합니다.</div></div>';

  h+='</div>';
  for(var _t=1;_t<5;_t++) h+='<div id=panel'+_t+' class=tabpanel style="display:none">'+placeholderCard(_t)+'</div>';
  out.innerHTML=h;

  // 화면을 그린 뒤 무거운 것들을 비동기로 채운다 (KOSIS 추이 / 상세 등급 40개)
  loadTrends(d);
  loadGrades(d);

  // Leaflet 지도 (일반/위성 토글 + 클릭 진단 + 반경원)
  try{
    if(window.L){
      if(_map){_map.remove();_map=null;}
      _map=L.map('map',{scrollWheelZoom:false}).setView([d.lat,d.lon],14);
      const osm=L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{attribution:'&copy; OpenStreetMap',maxZoom:19}).addTo(_map);
      const sat=L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',{attribution:'&copy; Esri World Imagery',maxZoom:19});
      L.control.layers({'일반 지도':osm,'위성/항공':sat},null,{position:'topright'}).addTo(_map);
      const ic=L.divIcon({className:'',html:'<div style="width:24px;height:24px;border-radius:50%;background:#dc2626;border:3px solid #fff;box-shadow:0 2px 8px rgba(0,0,0,.3)"></div>',iconSize:[24,24],iconAnchor:[12,12]});
      L.marker([d.lat,d.lon],{icon:ic}).addTo(_map).bindPopup(esc(d.address));
      if(d.radius){L.circle([d.lat,d.lon],{radius:d.radius,color:'#0f172a',weight:1,fillColor:'#0f172a',fillOpacity:.05}).addTo(_map);}
      _map.on('click',function(e){ if(_drawMode){addVertex(e.latlng.lat,e.latlng.lng);}else{runAt(e.latlng.lat,e.latlng.lng);} });
      _map.on('dblclick',function(e){ if(_drawMode){ if(_polyPts.length>=1){_polyPts.pop();_redrawVerts();_renderZoneInfo(false);} finishDraw(); } }); if(_polyPts&&_polyPts.length>=3){try{_polyLayer=L.polygon(_polyPts,{color:'#dc2626',weight:2,fillColor:'#dc2626',fillOpacity:.12}).addTo(_map);_renderZoneInfo(true);_updateDrawBtns();}catch(e){}} _refreshZoneList();
      setTimeout(()=>{if(_map)_map.invalidateSize();},200);
    }
  }catch(e){}

  // 카카오 로드뷰 인라인(대상지 좌표 자동)
  try{
    const rv=document.getElementById('road');
    if(rv){
      if(window.kakao && kakao.maps){
        kakao.maps.load(function(){
          try{
            const pos=new kakao.maps.LatLng(d.lat,d.lon);
            const roadview=new kakao.maps.Roadview(rv);
            const client=new kakao.maps.RoadviewClient();
            client.getNearestPanoId(pos,80,function(panoId){
              if(panoId){roadview.setPanoId(panoId,pos);setTimeout(()=>roadview.relayout&&roadview.relayout(),200);}
              else{rv.innerHTML='<div style="padding:20px;color:var(--n400);font-size:13px">이 지점 인근에 로드뷰가 없습니다. 아래 \'카카오 로드뷰 열기\'로 확인하세요.</div>';}
            });
          }catch(e){rv.innerHTML='<div style="padding:20px;color:var(--n400);font-size:13px">로드뷰를 표시할 수 없습니다.</div>';}
        });
      }else{
        // 키 미설정과 SDK 로드 실패(도메인 미등록·네트워크)를 구분하지 못하므로 단정하지 않는다
        rv.innerHTML='<div style="padding:20px;color:var(--n400);font-size:13px">카카오 지도 SDK를 불러오지 못했습니다(키 미설정 또는 도메인 미등록). 아래 \'카카오 로드뷰 열기\'로 확인하세요.</div>';
      }
    }
  }catch(e){}
}

// 구역계(폴리곤) 입력
function _fmtArea(m2){ if(m2>=1000000) return (m2/1000000).toFixed(2)+' km²'; return Math.round(m2).toLocaleString()+' m² ('+Math.round(m2/3.3058).toLocaleString()+'평)'; }
function _polyArea(pts){ if(pts.length<3)return 0; var R=6378137,rad=Math.PI/180,s=0; for(var i=0;i<pts.length;i++){var a=pts[i],b=pts[(i+1)%pts.length]; s+=(b[1]-a[1])*rad*(2+Math.sin(a[0]*rad)+Math.sin(b[0]*rad));} return Math.abs(s*R*R/2); }
function _centroid(pts){ var la=0,lo=0; pts.forEach(function(p){la+=p[0];lo+=p[1];}); return [la/pts.length,lo/pts.length]; }
function _distM(a,b){ var R=6378137,rad=Math.PI/180,dLat=(b[0]-a[0])*rad,dLon=(b[1]-a[1])*rad; var x=Math.sin(dLat/2)*Math.sin(dLat/2)+Math.cos(a[0]*rad)*Math.cos(b[0]*rad)*Math.sin(dLon/2)*Math.sin(dLon/2); return 2*R*Math.asin(Math.sqrt(x)); }
function startDraw(){ if(!_map)return; clearDraw(true); _drawMode=true; try{_map.doubleClickZoom.disable();}catch(e){} var mc=document.querySelector('.mapcard'); if(mc)mc.classList.add('drawing'); var st=document.getElementById('drawstat'); if(st)st.textContent='✏️ 그리기 모드 — 지도를 클릭해 꼭짓점을 찍으세요(3개 이상). 마지막 점을 더블클릭하면 완료됩니다.'; _updateDrawBtns(); }
function addVertex(lat,lng){ _polyPts.push([lat,lng]); _redrawVerts(); _renderZoneInfo(false); _updateDrawBtns(); }
function _redrawVerts(){ if(_vtxLayer){_map.removeLayer(_vtxLayer);_vtxLayer=null;} _vtxLayer=L.layerGroup().addTo(_map); _polyPts.forEach(function(p,i){ _vtxLayer.addLayer(L.circleMarker(p,{radius:i===_polyPts.length-1?6:5,color:'#dc2626',fillColor:i===_polyPts.length-1?'#dc2626':'#fff',fillOpacity:1,weight:2})); }); if(_polyLine){_map.removeLayer(_polyLine);_polyLine=null;} if(_polyPts.length>=2)_polyLine=L.polyline(_polyPts,{color:'#dc2626',weight:2,dashArray:'5,5'}).addTo(_map); }
function undoVertex(){ if(!_polyPts.length)return; _polyPts.pop(); _redrawVerts(); _renderZoneInfo(false); _updateDrawBtns(); }
function _drawPolygon(){ if(_polyLine){_map.removeLayer(_polyLine);_polyLine=null;} if(_polyLayer){_map.removeLayer(_polyLayer);_polyLayer=null;} _polyLayer=L.polygon(_polyPts,{color:'#dc2626',weight:2,fillColor:'#dc2626',fillOpacity:.12}).addTo(_map); try{_map.fitBounds(_polyLayer.getBounds(),{padding:[20,20]});}catch(e){} _renderZoneInfo(true); _updateDrawBtns(); }
function finishDraw(){ var st2=document.getElementById('drawstat'); if(_polyPts.length<3){ if(st2)st2.textContent='⚠️ 꼭짓점을 3개 이상 찍어야 구역계가 완성됩니다. (현재 '+_polyPts.length+'개)'; return; } _drawMode=false; try{_map.doubleClickZoom.enable();}catch(e){} var mc=document.querySelector('.mapcard'); if(mc)mc.classList.remove('drawing'); if(st2)st2.textContent='✅ 구역계 완성 — [이 구역계로 분석]을 누르면 이 구역 중심으로 진단합니다. [저장]으로 재사용할 수 있습니다.'; _drawPolygon(); }
function clearDraw(silent){ _polyPts=[]; if(_map){ if(_polyLine)_map.removeLayer(_polyLine); if(_polyLayer)_map.removeLayer(_polyLayer); if(_vtxLayer)_map.removeLayer(_vtxLayer); try{_map.doubleClickZoom.enable();}catch(e){}} _polyLine=null;_polyLayer=null;_vtxLayer=null;_zoneCentroid=null;_zoneRadius=null;_extR=0; if(!silent){_drawMode=false; var mc=document.querySelector('.mapcard'); if(mc)mc.classList.remove('drawing'); var st=document.getElementById('drawstat'); if(st)st.textContent='';} _renderZoneInfo(false); _updateDrawBtns(); }
function _renderZoneInfo(closed){ var el=document.getElementById('drawinfo'); if(!el)return; if(!_polyPts.length){el.innerHTML='';var s0=document.getElementById('drawstat');if(s0&&!_drawMode)s0.textContent='';return;} var c=_centroid(_polyPts); _zoneCentroid=c; var mx=0; _polyPts.forEach(function(p){mx=Math.max(mx,_distM(c,p));}); _zoneRadius=Math.min(3000,Math.max(300,Math.round(mx),_extR||0)); var area=closed?_polyArea(_polyPts):0; el.innerHTML='<b>꼭짓점</b> '+_polyPts.length+'개'+(closed?(' · <b>면적</b> '+_fmtArea(area)+' · <b>중심</b> '+c[0].toFixed(5)+', '+c[1].toFixed(5)+' · <b>분석반경</b> '+_zoneRadius+'m'):' (그리는 중…)'); }
function _updateDrawBtns(){ var closed=!!_polyLayer; var d0=document.getElementById('btnDraw'),u=document.getElementById('btnUndo'),f=document.getElementById('btnFinish'),a=document.getElementById('btnAnalyze'),s=document.getElementById('btnSave'); if(d0)d0.style.display=_drawMode?'none':''; if(u)u.style.display=(_drawMode&&_polyPts.length>=1)?'':'none'; if(f)f.style.display=(_drawMode&&_polyPts.length>=3)?'':'none'; if(a)a.style.display=closed?'':'none'; if(s)s.style.display=closed?'':'none'; }
async function analyzeZone(){
  if(!_zoneCentroid||_polyPts.length<3){alert('먼저 구역계를 완성하세요.');return;}
  RADIUS=_zoneRadius||RADIUS;
  // 꼭짓점을 그대로 보낸다 → 서버가 원으로 받아온 뒤 폴리곤 내부 점포만 걸러낸다
  const p=_polyPts.map(function(q){return q[0].toFixed(6)+','+q[1].toFixed(6);}).join(';');
  const d=await _diagnose('/api/diagnose?lat='+_zoneCentroid[0]+'&lon='+_zoneCentroid[1]
    +'&radius='+RADIUS+'&poly='+encodeURIComponent(p),'구역계 내부를 집계하는 중…');
  if(d&&d.address) document.getElementById('addr').value=d.address;
}
function saveZone(){ if(!_polyPts.length){alert('저장할 구역계가 없습니다.');return;} var name=prompt('구역계 이름 (예: 산청 사업구역 2026)'); if(!name)return; var z=JSON.parse(localStorage.getItem('soetae_zones')||'{}'); z[name]={pts:_polyPts,addr:document.getElementById('addr').value,ts:Date.now()}; localStorage.setItem('soetae_zones',JSON.stringify(z)); _refreshZoneList(); alert('저장됨: '+name); }
function _refreshZoneList(){ var sel=document.getElementById('zoneSel'); if(!sel)return; var z=JSON.parse(localStorage.getItem('soetae_zones')||'{}'); var ns=Object.keys(z); sel.innerHTML='<option value="">저장된 구역계… ('+ns.length+')</option>'+ns.map(function(n){return '<option value="'+esc(n)+'">'+esc(n)+'</option>';}).join(''); }
// 구역계는 브라우저 localStorage에만 있어 캐시를 지우면 사라진다(미결 11).
// Cloudtype에 영속 디스크를 붙이지 못해 서버 저장은 보류하고, 파일로 내보내/가져오도록 한다.
// 백업이자 팀 공유 수단이다 — 파일 하나를 건네면 상대 브라우저에 그대로 들어간다.
function exportZones(){
  var z=JSON.parse(localStorage.getItem('soetae_zones')||'{}');
  var n=Object.keys(z).length;
  if(!n){alert('저장된 구역계가 없습니다. [저장]으로 먼저 등록하세요.');return;}
  var payload={_type:'soetae_zones', _version:1, _exported:new Date().toISOString(), zones:z};
  var url=URL.createObjectURL(new Blob([JSON.stringify(payload,null,2)],{type:'application/json'}));
  var a=document.createElement('a');
  a.href=url; a.download='구역계_'+n+'건_'+new Date().toISOString().slice(0,10)+'.json';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(function(){URL.revokeObjectURL(url);},1000);
}
function importZones(inp){
  var f=inp.files&&inp.files[0]; if(!f)return;
  var r=new FileReader();
  r.onload=function(){
    try{
      var d=JSON.parse(r.result);
      var incoming=(d&&d.zones)?d.zones:d;   // 예전 형식(zones 없이 통째)도 받아준다
      if(!incoming||typeof incoming!=='object') throw new Error('형식을 알 수 없습니다');
      var cur=JSON.parse(localStorage.getItem('soetae_zones')||'{}');
      var added=0, renamed=0, skipped=0;
      for(var k in incoming){
        var v=incoming[k];
        if(!v||!v.pts||!v.pts.length){skipped++;continue;}
        var name=k;
        if(cur[name]){                       // 이름이 겹치면 덮어쓰지 않고 사본으로 넣는다
          var i=2; while(cur[name+' ('+i+')']) i++;
          name=name+' ('+i+')'; renamed++;
        }
        cur[name]=v; added++;
      }
      localStorage.setItem('soetae_zones',JSON.stringify(cur));
      _refreshZoneList();
      alert('가져오기 완료 — '+added+'건 추가'
        +(renamed?(' (이름 중복 '+renamed+'건은 사본으로 저장)'):'')
        +(skipped?(' · 좌표 없어 건너뜀 '+skipped+'건'):''));
    }catch(e){ alert('가져오기 실패: '+e.message); }
    inp.value='';
  };
  r.readAsText(f);
}
function loadZone(name){ if(!name||!_map)return; var z=JSON.parse(localStorage.getItem('soetae_zones')||'{}'); var zz=z[name]; if(!zz)return; _extR=0; _polyPts=zz.pts.slice(); if(zz.addr)document.getElementById('addr').value=zz.addr; _drawMode=false; var mc=document.querySelector('.mapcard'); if(mc)mc.classList.remove('drawing'); if(_vtxLayer){_map.removeLayer(_vtxLayer);_vtxLayer=null;} _drawPolygon(); }

async function runAt(lat, lon){
  RADIUS = RADIUS || 500;
  const d=await _diagnose('/api/diagnose?lat='+lat+'&lon='+lon+'&radius='+RADIUS,'선택 지점을 진단하는 중…');
  if(d&&d.address) document.getElementById('addr').value=d.address;
}

// 바깥 앱(DAYZ 등)이 대상지 구역계를 주소창 값으로 넘기면 바로 그 구역을 진단한다.
// ?poly=lat,lng;lat,lng;... (또는 ?ring=) · ?radius= (또는 ?r=). 값이 없거나 틀리면 평소대로 기본 화면.
// 받는 것은 좌표뿐이다 — 키·계정 값은 받지도 쓰지도 않는다.
function _zoneFromUrl(){
  try{
    const q=new URLSearchParams(location.search);
    const raw=q.get('poly')||q.get('ring'); if(!raw)return null;
    const pts=raw.split(';').map(function(t){return t.split(',').map(function(v){return v.trim()===''?NaN:Number(v);});});
    if(pts.length<3||pts.length>2000)return null;
    // 한 점이라도 틀리면 통째로 받지 않는다(기본 화면 그대로)
    if(pts.some(function(a){return a.length!==2||!(a[0]>32&&a[0]<39.5&&a[1]>123&&a[1]<132.5);}))return null;
    const f=pts[0], l=pts[pts.length-1]; if(f[0]===l[0]&&f[1]===l[1])pts.pop();
    const uniq={}; pts.forEach(function(a){uniq[a[0]+','+a[1]]=1;}); if(Object.keys(uniq).length<3)return null;
    if(_polyArea(pts)<1)return null;   // 일직선·한 점처럼 면적이 없는 구역
    const rr=q.get('radius')||q.get('r'); let r=null;
    if(rr!=null&&rr!==''){ r=Number(rr); if(!(isFinite(r)&&r>0))return null; r=Math.min(3000,Math.max(100,Math.round(r))); }
    return {pts:pts, r:r, name:(q.get('site_name')||'').slice(0,80)};
  }catch(e){return null;}
}
(function(){
  const z=_zoneFromUrl(); if(!z)return;
  _polyPts=z.pts.slice(); _extR=z.r||0;
  // 지도·안내칸은 첫 진단 뒤에 생기므로 중심·반경을 여기서 직접 잡는다(_renderZoneInfo 와 같은 셈)
  const c=_centroid(_polyPts); let mx=0; _polyPts.forEach(function(p){mx=Math.max(mx,_distM(c,p));});
  _zoneCentroid=c; _zoneRadius=Math.min(3000,Math.max(300,Math.round(mx),_extR));
  if(z.name){ const st=document.getElementById('drawstat'); if(st)st.textContent='받은 대상지: '+z.name; }
  analyzeZone();
})();
</script></div></body></html>"""

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
