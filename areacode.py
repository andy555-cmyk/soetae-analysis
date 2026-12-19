"""쇠퇴진단 등급표·통계청 시계열을 부를 시군구 코드 고르기 (12/20)

지오코더(브이월드 역지오코딩)가 주는 법정동 코드 앞 5자리는 등급표 코드와 다를 때가 있다.
 · 일반구: 성남시 수정구 41131 · 전주시 완산구 52111 → 등급표는 시 단위(41130 · 45110)
 · 바뀐 시도 번호: 전북특별자치도 52 → 등급표(2023)는 옛 45 · 강원특별자치도 51 → 옛 42
 · 전남광주통합특별시 12(2026~): 목포 12110 → 옛 전남 46110 (광주 자치구는 옛 29)
   12 뒤 세 자리는 옛 전남·광주 번호와 겹칠 수 있어(목포 110 · 광주 동구 110) 이름으로 옛 번호를 찾는다.
12/20 실측(라이브 /api/grades?year=2023): 41131·52111·45111·12110 → 0개 · 41130·45110·46110 → 37개.
"""
from __future__ import annotations   # 운영 서버 파이썬이 3.9 일 수 있어 str | None 표기를 미룸

# 자치구가 등급 단위인 특별시·광역시(일반구가 아님)
METRO = {"11", "26", "27", "28", "29", "30", "31"}

# 전남광주통합특별시 시군구 이름 → 옛 코드(행정안전부 법정동코드, 2025년까지)
OLD_JEONNAM_GWANGJU = {
    "목포시": "46110", "여수시": "46130", "순천시": "46150", "나주시": "46170", "광양시": "46230",
    "담양군": "46710", "곡성군": "46720", "구례군": "46730", "고흥군": "46770", "보성군": "46780",
    "화순군": "46790", "장흥군": "46800", "강진군": "46810", "해남군": "46820", "영암군": "46830",
    "무안군": "46840", "함평군": "46860", "영광군": "46870", "장성군": "46880", "완도군": "46890",
    "진도군": "46900", "신안군": "46910",
    "동구": "29110", "서구": "29140", "남구": "29155", "북구": "29170", "광산구": "29200",
}


def _old_by_name(name: str) -> str | None:
    n = str(name or "").strip()
    if n in OLD_JEONNAM_GWANGJU:
        return OLD_JEONNAM_GWANGJU[n]
    for k, v in OLD_JEONNAM_GWANGJU.items():   # 「광주 동구」「목포시 …」처럼 앞뒤가 붙어 와도
        if n.endswith(" " + k) or n.startswith(k + " "):
            return v
    return None


def legacy_code(code: str, sigungu_name: str = "") -> str:
    """통계청 30년 시계열용 — 새로 생긴 시도 번호(12)만 옛 번호로. 나머지는 그대로(52·51 은 통계청이 새 번호로 이어 줌)."""
    c = str(code or "")
    if len(c) == 5 and c[:2] == "12":
        return _old_by_name(sigungu_name) or c
    return c


def grade_candidates(code: str, sigungu_name: str = "") -> list[str]:
    """등급표를 찾아볼 코드 — 맞을 가능성이 큰 것부터(없는 코드마다 정부 API 를 수십 번 두드리지 않게).
    원래 코드도 맨 뒤에 꼭 넣는다(규칙이 틀렸을 때 예전과 같게)."""
    c = str(code or "")
    if len(c) != 5 or not c.isdigit():
        return [c] if c else []
    base = legacy_code(c, sigungu_name)
    gu = city_name(sigungu_name) != str(sigungu_name or "")   # 이름이 「○○시 ○○구」일 때만 일반구로 본다(증평군 43745 → 영동군 43740 으로 잘못 가던 것)
    levels = ([base[:4] + "0"] if gu and base[:2] not in METRO and base[4] != "0" else []) + [base]
    out: list[str] = []
    for x in levels:
        if x[:2] == "52":
            out += ["45" + x[2:], x]      # 전북: 등급표는 옛 번호로만 줌(12/20 실측)
        elif x[:2] == "51":
            out += [x, "42" + x[2:]]      # 강원: 새 번호로 줌, 안 되면 옛 번호
        else:
            out.append(x)
    out.append(c)
    seen, uniq = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            uniq.append(x)
    return uniq


def city_name(sigungu_name: str) -> str:
    """「성남시 수정구」 → 「성남시」(일반구를 시 단위로 볼 때 이름)"""
    p = str(sigungu_name or "").split()
    return p[0] if len(p) >= 2 and p[0].endswith("시") and p[1].endswith("구") else str(sigungu_name or "")


def is_city_level(raw: str, chosen: str) -> bool:
    """고른 코드가 일반구의 「시」 코드인가(성남 수정구 41131 → 41130)"""
    return bool(raw and chosen and len(raw) == 5 and len(chosen) == 5 and raw[4] != "0" and chosen[4] == "0" and raw[2:4] == chosen[2:4])


def grade_note(raw: str, chosen: str, sigungu_name: str = "", year: str = "") -> str | None:
    """등급표를 원래 코드가 아닌 코드로 받았으면 화면에 밝힐 한 줄"""
    if not raw or not chosen or raw == chosen:
        return None
    parts = []
    if is_city_level(raw, chosen) and city_name(sigungu_name) != str(sigungu_name or ""):   # 이름이 「○○시 ○○구」일 때만(광주 자치구 새 12 코드가 우연히 맞는 경우 막기)
        parts.append(f"정부 등급표가 일반구가 아니라 시 단위라 {city_name(sigungu_name)} 값")
    if raw[:2] != chosen[:2]:
        parts.append(f"{str(year) + '년 ' if year else ''}등급표가 옛 시군구 코드라 {chosen}로 받음")
    return "쇠퇴진단 등급: " + " · ".join(parts) if parts else None
