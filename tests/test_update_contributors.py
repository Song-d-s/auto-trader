import unittest

import subprocess
import tempfile
from pathlib import Path

from scripts.update_contributors import (
    classify_pr,
    is_counted,
    rank_contributors,
    render_contributors_md,
    update_readme_block,
    verify_git_working_tree,
    verify_porcelain_only,
    verify_readme_table_only,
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

    def test_verify_readme_table_only_rejects_outside_changes(self):
        base = "intro\n<!-- CONTRIBUTORS:START -->\nold\n<!-- CONTRIBUTORS:END -->\nfooter\n"
        good = update_readme_block(base, "new table\nrows")
        verify_readme_table_only(base, good)  # no exception
        with self.assertRaises(ValueError):
            verify_readme_table_only(base, "changed intro\n" + good)
        with self.assertRaises(ValueError):
            verify_readme_table_only(base, good.replace("\nfooter\n", "\nchanged footer\n"))
        with self.assertRaises(ValueError):
            verify_readme_table_only(base, good + "\n<!-- CONTRIBUTORS:START -->")

    def test_verify_porcelain_only_allowlist(self):
        self.assertEqual(
            verify_porcelain_only(" M CONTRIBUTORS.md\n M README.md\n"),
            ["CONTRIBUTORS.md", "README.md"],
        )
        self.assertEqual(verify_porcelain_only(""), [])
        for bad in (
            " M config.json\n",
            "?? extra.py\n",
            "M  .github/workflows/ci.yml\n",
            "A  CONTRIBUTORS.md.bak\n",
            "R  README.md -> docs/OTHER.md\n",
        ):
            with self.assertRaises(ValueError):
                verify_porcelain_only(bad)

    def test_git_working_tree_guard_in_real_git_repo(self):
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init", "-q"], cwd=td, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=td, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=td, check=True)
            readme = Path(td) / "README.md"
            readme.write_text(
                f"top\n<!-- CONTRIBUTORS:START -->\nx\n<!-- CONTRIBUTORS:END -->\nbottom\n",
                encoding="utf-8",
            )
            (Path(td) / "CONTRIBUTORS.md").write_text("c1\n", encoding="utf-8")
            (Path(td) / "src.txt").write_text("keep\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=td, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=td, check=True)

            # Clean tree -> verified, no changes
            self.assertEqual(verify_git_working_tree(td), [])

            # Allowed: contributors + README table only
            (Path(td) / "CONTRIBUTORS.md").write_text("c2\n", encoding="utf-8")
            readme.write_text(
                f"top\n<!-- CONTRIBUTORS:START -->\nupdated\n<!-- CONTRIBUTORS:END -->\nbottom\n",
                encoding="utf-8",
            )
            self.assertEqual(set(verify_git_working_tree(td)), {"CONTRIBUTORS.md", "README.md"})

            # Disallowed: unrelated tracked file modified
            (Path(td) / "src.txt").write_text("mutated\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_git_working_tree(td)
            (Path(td) / "src.txt").write_text("keep\n", encoding="utf-8")

            # Disallowed: README outside table edited
            readme.write_text(
                f"top EDITED\n<!-- CONTRIBUTORS:START -->\nupdated\n<!-- CONTRIBUTORS:END -->\nbottom\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                verify_git_working_tree(td)

            # Disallowed: untracked stray file left behind
            readme.write_text(
                f"top\n<!-- CONTRIBUTORS:START -->\nupdated\n<!-- CONTRIBUTORS:END -->\nbottom\n",
                encoding="utf-8",
            )
            (Path(td) / "stray.log").write_text("log", encoding="utf-8")
            with self.assertRaises(ValueError):
                verify_git_working_tree(td)


if __name__ == "__main__":
    unittest.main()
