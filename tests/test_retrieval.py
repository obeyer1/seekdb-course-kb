import unittest

from app.retrieval import MAX_TERMS, TOP_K, keyword_expression, keyword_weights, select_sources


def hit(mid=1, pos=0, text="函数依赖和候选键", *, distance=0.25, matched=0, private=False, prev=None, after=None):
    return dict(material_id=mid, position=pos, content=text, previous_content=prev, next_content=after,
                distance=distance, matched=matched, visibility="private" if private else "course")


class RetrievalTest(unittest.TestCase):
    def test_compound_question_keeps_final_request(self):
        terms = keyword_weights("请分别给出 BCNF 的定义、选课表中“教师 → 课程”违规的原因和具体拆表方案，并告诉我笔记里的复习代号。")
        self.assertEqual(len(terms), MAX_TERMS)
        self.assertTrue({"bcnf", "定义", "复习", "习代", "代号"}.issubset(terms))

    def test_mixed_terms_and_aliases(self):
        weights = keyword_weights("什么是 ＢＣＮＦ、3NF 和行级锁？")
        self.assertEqual(weights, {"bcnf": 3, "3nf": 3, "行锁": 1})
        sql, params = keyword_expression(weights)
        self.assertEqual(params, ["bcnf", "3nf", "行锁", "行级锁"])
        self.assertEqual(sql.count("%s"), len(params))
        self.assertNotIn("bcnf", sql)
        self.assertLessEqual(len(keyword_weights(" ".join(f"t{i}" for i in range(100)))), MAX_TERMS)
        self.assertEqual(keyword_expression(keyword_weights("？")), ("0", []))

    def test_semantic_and_literal_recall_and_abstention(self):
        self.assertEqual(select_sources([hit(distance=0.8)], 3), [])
        hits = [hit(distance=0.2), hit(2, text="实验代号 QX123", distance=0.91, matched=3)]
        self.assertEqual([s["material_id"] for s in select_sources(hits, 3)], [1, 2])

    def test_bridge_merges_ranges_and_preserves_best_position(self):
        hits = [hit(pos=1, text="分块一", prev="分块零", after="分块二", distance=0.1),
                hit(pos=5, text="分块五", prev="分块四", after="分块六", distance=0.2),
                hit(pos=3, text="分块三", prev="分块二", after="分块四")]
        result = select_sources(hits, 0)
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]["position"], result[0]["context_start"], result[0]["context_end"]), (1, 0, 6))
        self.assertEqual(result[0]["excerpt"], "分块零 分块一 分块二 分块三 分块四 分块五 分块六")

    def test_near_duplicates_and_shifted_windows(self):
        text = "课程示例中每个学生可以选修多门课程，每位老师都在教一门课。"
        hits = [hit(text=text), hit(2, text=text), hit(3, text=text[3:] + "更多内容")]
        self.assertEqual(len(select_sources(hits, 0)), 1)

    def test_reserve_both_scopes_without_forcing_unrelated_private_content(self):
        hits = [hit(i, text=f"样例{i:03}的内容{i:03}") for i in range(10)]
        hits += [hit(11, text="复习计划", private=True, distance=0.34),
                 hit(12, text="无关信息", private=True, distance=0.9)]
        result = select_sources(hits, 0)
        self.assertEqual(len(result), TOP_K)
        self.assertIn(11, [s["material_id"] for s in result])
        self.assertNotIn(12, [s["material_id"] for s in result])
