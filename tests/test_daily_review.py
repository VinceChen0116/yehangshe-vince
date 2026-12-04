"""daily_review：灰色 ⚡ 分类、同向走势计算（0 配额）。python3 -m unittest tests.test_daily_review -v"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import daily_review as R   # noqa: E402


def P(ts, score, rs=(), d="CALL", gates=3, state="TREND_WATCH", spot=100.0):
    return {"ts": ts, "state": state, "direction": d, "lead_score": score, "aligned_gates": gates, "reasons": list(rs), "spot": spot}


class TestDailyReview(unittest.TestCase):
    def test_near_kinds_and_dedupe(self):
        b = R.BUCKET_MS
        ps = [P(0, 61), P(1000, 63),                                  # 同桶取最高分 63 → 差 ≤3 分
              P(b, 75, ["overextended_call_chase_suppressed"]),      # 追涨保护
              P(2 * b, 70),                                           # 分数够、价未跟上
              P(3 * b, 59), P(3 * b + 5, 64, gates=2),                # 不够格
              P(4 * b, 64, d="PUT")]                                  # 该桶已点火 → 不算
        ms = R.near_markers(ps, fired={(4, "PUT")})
        self.assertEqual(sorted((m["kind"], m["score"]) for m in ms),
                         [("near_chase", 75), ("near_lag", 70), ("near_short", 63)])

    def test_follow_signed(self):
        series = [(i * 60_000, 100.0 + i) for i in range(40)]         # 每分钟涨 1 点
        up = R.follow({"ts": 0, "dir": "CALL", "spot": 100.0}, series)
        dn = R.follow({"ts": 0, "dir": "PUT", "spot": 100.0}, series)
        self.assertEqual((up[5], up[15], up[30]), (5.0, 15.0, 30.0))
        self.assertEqual(dn[15], -15.0)
        late = R.follow({"ts": 30 * 60_000, "dir": "CALL", "spot": 130.0}, series)
        self.assertIsNone(late[15])                                   # 收盘前不足 15 分钟


if __name__ == "__main__":
    unittest.main()
