"""등급표 코드 고르기(12/20): 일반구 → 시 · 전북 52 → 45 · 전남광주통합 12 → 옛 46/29. 정부 API 는 가짜로 바꿔 끼운다."""
import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import areacode
import app

HAS = {"41130", "45110", "46110", "26110", "29110"}   # 12/20 라이브 /api/grades 실측: 등급이 있는 코드
GEO = {
    "성남": {"lat": 37.44, "lon": 127.14, "ldongCd": "4113110100", "sigungu": "성남시 수정구", "emd": "신흥동", "address": "경기도 성남시 수정구 신흥동 6092", "source": "vworld_rev"},
    "전주": {"lat": 35.81, "lon": 127.15, "ldongCd": "5211110100", "sigungu": "전주시 완산구", "emd": "중앙동", "address": "전북특별자치도 전주시 완산구", "source": "vworld_rev"},
    "목포": {"lat": 34.79, "lon": 126.38, "ldongCd": "1211010100", "sigungu": "목포시", "emd": "호남동", "address": "전남광주통합특별시 목포시 호남동 1-864", "source": "vworld_rev"},
    "부산중구": {"lat": 35.10, "lon": 129.03, "ldongCd": "2611010100", "sigungu": "중구", "emd": "광복동", "address": "부산광역시 중구 광복동2가 17", "source": "vworld_rev"},
    "울산없음": {"lat": 35.5, "lon": 129.3, "ldongCd": "3171010100", "sigungu": "울주군", "emd": "언양읍", "address": "울산광역시 울주군", "source": "vworld_rev"},
}


class T(unittest.TestCase):
    def setUp(self):
        self.calls = []; self.kosis = []
        ok = lambda code: code in HAS
        app._fetch_year = lambda code, year: (self.calls.append(code) or ([{"mean": "노후건축물비율 등급", "value": 3}] if ok(code) else []), [{"name": "노후건축물비율", "value": 41.0, "unit": "%"}] if ok(code) else [])
        app.commercial.stores_in_radius = lambda *a, **k: []
        app.building.title_info = lambda *a, **k: None
        app.decline_idx.old_building_robust = lambda *a, **k: None
        app.kosis.population_legal = lambda code, y: (self.kosis.append(code) or None)
        app.vacancy.load = lambda *a, **k: None
        app.vacancy.save = lambda *a, **k: None

    def run_at(self, k):
        app.geocode.reverse_geocode = lambda la, lo: dict(GEO[k])
        return app.diagnose(latlon=(GEO[k]["lat"], GEO[k]["lon"]))

    def test_seongnam_city_level(self):
        d = self.run_at("성남")
        self.assertFalse(d["no_grade"]); self.assertEqual(d["grade_code"], "41130"); self.assertEqual(d["sigungu_code"], "41131", "예전 칸은 그대로"); self.assertEqual(d["trend_code"], "41131")
        self.assertEqual(d["grade_area"], "성남시"); self.assertIn("시 단위", d["grade_note"]); self.assertEqual(self.calls[0], "41130")
        self.assertEqual(self.kosis, ["41131"], "인구 시계열은 예전처럼 구 코드")

    def test_jeonju_old_sido(self):
        d = self.run_at("전주")
        self.assertFalse(d["no_grade"]); self.assertEqual(d["grade_code"], "45110"); self.assertEqual(d["trend_code"], "52111"); self.assertEqual(self.calls, ["45110"], "맞을 코드부터 — 헛호출 없음")

    def test_mokpo_merged_province(self):
        d = self.run_at("목포")
        self.assertFalse(d["no_grade"]); self.assertEqual(d["grade_code"], "46110"); self.assertEqual(d["trend_code"], "46110"); self.assertEqual(d["sigungu_code"], "12110"); self.assertIn("46110", d["grade_note"])
        self.assertEqual(self.kosis, ["46110"], "통계청 30년 시계열은 옛 코드로")

    def test_metro_unchanged(self):
        d = self.run_at("부산중구")
        self.assertEqual(d["sigungu_code"], "26110"); self.assertEqual(d["grade_code"], "26110"); self.assertIsNone(d["grade_note"]); self.assertEqual(self.calls, ["26110"])

    def test_no_grade_still_no_grade(self):
        d = self.run_at("울산없음")
        self.assertTrue(d["no_grade"]); self.assertEqual(d["sigungu_code"], "31710"); self.assertIsNone(d["grade_note"]); self.assertEqual(self.calls[0], "31710")

    def test_candidates(self):
        self.assertEqual(areacode.grade_candidates("41131", "성남시 수정구"), ["41130", "41131"])
        self.assertEqual(areacode.grade_candidates("52111", "전주시 완산구"), ["45110", "52110", "45111", "52111"])
        self.assertEqual(areacode.grade_candidates("12110", "목포시"), ["46110", "12110"])
        self.assertEqual(areacode.grade_candidates("12110", "동구"), ["29110", "12110"], "같은 뒤 세 자리라도 이름으로")
        self.assertEqual(areacode.grade_candidates("11110", "종로구"), ["11110"])
        self.assertEqual(areacode.grade_candidates("41800", "연천군"), ["41800"])
        self.assertEqual(areacode.grade_candidates("", ""), [])
        self.assertEqual(areacode.grade_candidates("43745", "증평군"), ["43745"], "군 코드 끝자리가 0이 아니어도 일반구 아님(영동군 43740 으로 가지 않게)")
        self.assertEqual(areacode.grade_candidates("44825", "태안군"), ["44825"])
        self.assertEqual(areacode.grade_candidates("47111", "포항시 남구"), ["47110", "47111"])
        self.assertEqual(areacode.grade_candidates("41131", ""), ["41131"], "이름을 모르면 원래 코드만")


if __name__ == "__main__":
    unittest.main()


class TrendNameTest(unittest.TestCase):
    """/api/trend?code=12110&name=목포시 → 통계청은 옛 번호 46110 으로 부른다(이름 없으면 예전 그대로)"""
    def test_trend_legacy(self):
        import app as A
        seen = []
        with mock.patch.object(A.kosis, "trends", side_effect=lambda c, sy, ey: seen.append(c) or {"population": []}):
            cl = A.app.test_client()
            cl.get("/api/trend?code=12110&name=%EB%AA%A9%ED%8F%AC%EC%8B%9C")
            cl.get("/api/trend?code=12110")
            cl.get("/api/trend?code=41131&name=%EC%84%B1%EB%82%A8%EC%8B%9C%20%EC%88%98%EC%A0%95%EA%B5%AC")
        self.assertEqual(seen, ["46110", "12110", "41131"])
