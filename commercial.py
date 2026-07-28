"""상가(상권)정보 반경검색 - 소상공인시장진흥공단 (data.go.kr B553077).
현재 유효 엔드포인트: sdsc2 (구버전 sdsc 는 폐기됨 - 2026.07 확인).
클라우드 환경 안정화를 위해 HTTPS + 재시도 적용."""
import time, requests, collections, config

BASE = "https://apis.data.go.kr/B553077/api/open/sdsc2/storeListInRadius"

def _get_json(params, retries=3):
    last = None
    for i in range(retries):
        try:
            r = requests.get(BASE, params=params, timeout=30)
            return r.json()
        except Exception as e:
            last = e
            time.sleep(1.2 * (i + 1))
    raise last

def stores_in_radius(lon: float, lat: float, radius_m: int = 500):
    if not config.SBIZ_SERVICE_KEY:
        return None  # 키 없음 -> mock
    rows, page = [], 1
    while True:
        d = _get_json({
            "serviceKey": config.SBIZ_SERVICE_KEY, "radius": radius_m,
            "cx": lon, "cy": lat, "type": "json",
            "pageNo": page, "numOfRows": 1000,
        })
        body = d.get("body", {}) if isinstance(d, dict) else {}
        items = (body.get("items") or [])
        rows.extend(items)
        total = int(body.get("totalCount", 0) or 0)
        if page * 1000 >= total or not items:
            break
        page += 1
    return rows

def summarize(rows):
    """업종 구성/밀도 요약. 빈점포는 이 API에 없음 -> 업종분포로 상권 활력 간접 추정."""
    by_major = collections.Counter(x.get("indsLclsNm", "미분류") for x in rows)
    return {"total_stores": len(rows), "by_major_category": dict(by_major.most_common()),
            "note": "빈 점포/공실은 본 API에 없음. 시점별 상가 수 비교 또는 소상공인365 폐업률로 보완 필요."}

# --- 구역계(폴리곤) 내부 집계 -------------------------------------------------
# 상가 API는 반경(원) 검색만 지원한다. 그래서 "딱 그 구역계만 분석"하려면
# 폴리곤을 감싸는 원으로 넉넉히 받아온 뒤, 점포 좌표로 폴리곤 내부만 걸러내야 한다.
# (남실장님 요구사항: "진짜 딱 그 구역계만 딱 분석하게끔" — 의사결정 F-6)

def point_in_polygon(lon, lat, poly):
    """ray casting. poly는 [[lat, lon], ...]. 경계 위 점은 내부로 친다."""
    if not poly or len(poly) < 3 or lon is None or lat is None:
        return False
    inside = False
    n = len(poly)
    for i in range(n):
        ay, ax = poly[i][0], poly[i][1]          # a = (lat, lon)
        by, bx = poly[(i + 1) % n][0], poly[(i + 1) % n][1]
        if (ay > lat) != (by > lat):
            # 수평선 lat 에서의 교점 x 좌표
            x = (bx - ax) * (lat - ay) / ((by - ay) or 1e-12) + ax
            if lon < x:
                inside = not inside
    return inside

def _coord(row):
    for kx, ky in (("lon", "lat"), ("x", "y"), ("XCODE", "YCODE")):
        try:
            return float(row.get(kx)), float(row.get(ky))
        except (TypeError, ValueError):
            continue
    return None, None

def filter_in_polygon(rows, poly):
    """반경으로 받아온 점포 중 폴리곤 내부만 남긴다. 좌표가 없는 행은 제외한다.
    반환: (내부 점포 목록, 좌표 없어 판정 못한 건수)"""
    inside, unknown = [], 0
    for r in rows or []:
        lon, lat = _coord(r)
        if lon is None:
            unknown += 1
            continue
        if point_in_polygon(lon, lat, poly):
            inside.append(r)
    return inside, unknown

def polygon_area_m2(poly):
    """구면 다각형 면적(㎡). 프런트 _polyArea와 같은 식이라 화면 표기와 일치한다."""
    import math
    if not poly or len(poly) < 3:
        return 0.0
    R, rad, s = 6378137.0, math.pi / 180.0, 0.0
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        s += (b[1] - a[1]) * rad * (2 + math.sin(a[0] * rad) + math.sin(b[0] * rad))
    return abs(s * R * R / 2.0)

def polygon_centroid_radius(poly):
    """중심점과, 폴리곤 전체를 감싸는 최소 반경(m). 상가 API 조회 반경으로 쓴다."""
    import math
    if not poly:
        return None, None
    la = sum(p[0] for p in poly) / len(poly)
    lo = sum(p[1] for p in poly) / len(poly)
    R, rad = 6378137.0, math.pi / 180.0
    mx = 0.0
    for p in poly:
        dlat, dlon = (p[0] - la) * rad, (p[1] - lo) * rad
        h = math.sin(dlat / 2) ** 2 + math.cos(la * rad) * math.cos(p[0] * rad) * math.sin(dlon / 2) ** 2
        mx = max(mx, 2 * R * math.asin(min(1.0, math.sqrt(h))))
    return (la, lo), int(math.ceil(mx))
