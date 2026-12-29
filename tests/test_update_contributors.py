import unittest

from scripts.update_contributors import (
    classify_pr,
    is_counted,
    rank_contributors,
    render_contributors_md,
    update_readme_block,
)


def pr(login, additions=20, deletions=5, labels=(), title="Add thing", num=1, merged=True):
    return {
        "number": num,
        "title": title,
        "author": {"login": login},
        "labels": [{"name": l} for l in labels],
        "additions": additions,
        "deletions": deletions,
        "url": f"https://github.com/example/repo/pull/{num}",
        "mergedAt": "2026-12-30T00:00:00Z" if merged else None,
        "state": "MERGED" if merged else "OPEN",
    }


class TestContributorRanking(unittest.TestCase):
    def test_weights_adapter_beats_feature_beats_fix_beats_docs(self):
        self.assertEqual(classify_pr(pr("a", labels=["docs"])), "docs")
        prs = [
            pr("docster", labels=["docs"], num=1),
            pr("fixer", labels=["fix"], num=2),
            pr("featurer", labels=["feature"], num=3),
            pr("adapterer", labels=["adapter"], num=4),
        ]
        ranked = rank_contributors(prs)
        self.assertEqual([r["login"] for r in ranked], ["adapterer", "featurer", "fixer", "docster"])
        self.assertEqual([r["score"] for r in ranked], [5, 3, 2, 1])

    def test_label_precedence_over_title_and_title_fallback(self):
        self.assertEqual(classify_pr(pr("x", labels=["docs"], title="feat: big feature")), "docs")
        self.assertEqual(classify_pr(pr("x", title="feat: new thing")), "feature")
        self.assertEqual(classify_pr(pr("x", title="fix: crash")), "fix")
        self.assertEqual(classify_pr(pr("x", title="docs: readme")), "docs")
        self.assertEqual(classify_pr(pr("x", title="adapter: add venue")), "adapter")

    def test_trivial_diffs_bots_and_unmerged_ignored(self):
        prs = [
            pr("real", additions=15, deletions=5, labels=["feature"]),   # 20 lines >= 10
            pr("trivial", additions=3, deletions=2, labels=["adapter"]), # 5 lines < 10
            pr("dependabot[bot]", additions=50, deletions=50, labels=["feature"]),
            pr("github-actions[bot]", additions=50, deletions=0, labels=["feature"]),
            pr("unmerged", additions=50, labels=["feature"], merged=False),
        ]
        ranked = rank_contributors(prs)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["login"], "real")
        self.assertFalse(is_counted(pr("trivial", additions=9, deletions=0)))

    def test_scores_accumulate_across_prs_and_counts_by_kind(self):
        prs = [
            pr("alice", labels=["adapter"], num=1),
            pr("alice", labels=["docs"], num=2),
            pr("bob", labels=["fix"], num=3),
        ]
        ranked = rank_contributors(prs)
        self.assertEqual(ranked[0]["login"], "alice")
        self.assertEqual(ranked[0]["score"], 6)
        self.assertEqual(ranked[0]["kinds"]["adapter"], 1)
        self.assertEqual(ranked[0]["kinds"]["docs"], 1)
        self.assertEqual(ranked[0]["merged_prs"], 2)

    def test_markdown_render_and_readme_block_idempotent(self):
        md = render_contributors_md(rank_contributors([pr("alice", labels=["adapter"])]))
        self.assertIn("@alice", md)
        self.assertIn("no money on offer", md.lower())

        readme = "before\n<!-- CONTRIBUTORS:START -->\nold\n<!-- CONTRIBUTORS:END -->\nafter\n"
        updated = update_readme_block(readme, "TABLE")
        self.assertEqual(updated, "before\n<!-- CONTRIBUTORS:START -->\nTABLE\n<!-- CONTRIBUTORS:END -->\nafter\n")
        self.assertEqual(update_readme_block(updated, "TABLE"), updated)
        with self.assertRaises(ValueError):
            update_readme_block("no markers", "TABLE")


if __name__ == "__main__":
    unittest.main()
