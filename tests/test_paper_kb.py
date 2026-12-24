import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "plugins" / "paper-first-read" / "skills" / "paper-first-read"
sys.path.insert(0, str(SKILL / "scripts"))
import paper_kb as pk  # noqa: E402

PAGES = {
    1: "# A Study of Widgets\n\nAda Lovelace, 陈一\n\nWe ask whether widgets raise output. DOI 10.1234/w.1",
    2: "Our final sample has **2,522** firm-year observations from 2010 to 2020. The sentence continues on",
    3: "the following page. Widgets raise output by 12.5 percent. A limitation is that we study one country only.",
}


def item(text, page, evidence):
    return {"text": text, "page": page, "evidence": evidence}


def paper(**kw):
    d = {
        "title": "A Study of Widgets", "authors": ["Ada Lovelace", "陈一"], "year": "2024", "venue": "Journal of Widgets",
        "doi": "https://doi.org/10.1234/w.1", "summary": "部件提高产出。", "tags": ["部件 研究"],
        "research_question": [item("部件是否提高产出？", 1, "We ask whether widgets raise output")],
        "design": [], "data_sample": [item("2522 个观测。", 2, "final sample has 2,522 firm-year observations")],
        "model": [], "findings": [item("产出提高 12.5%。", 1, "Widgets raise output by 12.5 percent")],
        "limitations": [],
    }
    d.update(kw)
    return d


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "知识 库"
        os.environ["PFR_USER_CONFIG"] = str(self.root.parent / "user.json")
        os.environ.pop("PAPER_KB", None)
        self.run_("init", "--kb", self.root)
        self.pdf = self.root / "论文原文" / "widgets (v1).pdf"
        self.pdf.write_bytes(b"%PDF-1.4 fake")
        self.real = pk.mineru_extract
        pk.mineru_extract = lambda pdf, engine, wait: ({**PAGES, 4: "x" * 3000}, "mineru-standard")

    def tearDown(self):
        pk.mineru_extract = self.real
        self.tmp.cleanup()

    def run_(self, *args, code=0):
        out = StringIO()
        with redirect_stdout(out):
            rc = pk.main([str(a) for a in args])
        self.assertEqual(rc, code, out.getvalue())
        return out.getvalue()

    def save(self, d, code=0, *extra):
        f = self.root / "x.json"
        f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        return self.run_("save", self.pdf, "--kb", self.root, "--json-file", f, *extra, code=code)

    def note(self):
        return next((self.root / "文献笔记").glob("*.md"))


class Flow(Base):
    def test_full_flow_and_update_keeps_user_content(self):
        self.assertIn("待拆解 1 篇", self.run_("pending", "--kb", self.root))
        self.run_("extract", self.pdf, "--kb", self.root)
        out = self.save(paper())
        self.assertIn("页码由 1 更正为 3", out)
        self.assertIn("待拆解 0 篇", self.run_("pending", "--kb", self.root))
        n = self.note()
        t = n.read_text(encoding="utf-8")
        self.assertIn('tags: ["部件-研究"]', t)
        self.assertIn("[[论文原文/widgets (v1).pdf#page=3|p.3]]", t)
        self.assertIn("作者未在文中明确说明局限", t)
        t = t.replace('status: "已初读"', 'status: "精读中"\naliases:\n  - 部件')
        t = t.replace("first_read: ", 'first_read: "2020-01-01" #').rstrip() + "\n\n我的想法\n"
        n.write_text(t, encoding="utf-8")
        self.save(paper(summary="改过的概括。"))
        t = n.read_text(encoding="utf-8")
        for s in ("我的想法", 'status: "精读中"', "  - 部件", "2020-01-01", "改过的概括。"):
            self.assertIn(s, t)
        self.assertEqual(t.count(pk.BEGIN), 1)
        self.assertEqual(len(list((self.root / "文献笔记").glob("*.md"))), 1)

    def test_relative_path_gives_portable_link(self):
        self.run_("extract", self.pdf, "--kb", self.root)
        self.save(paper())
        old = os.getcwd()
        try:
            os.chdir(self.root)
            self.run_("save", "论文原文/widgets (v1).pdf")
        finally:
            os.chdir(old)
        self.assertNotIn("file://", self.note().read_text(encoding="utf-8"))

    def test_markdown_links(self):
        self.run_("init", "--kb", self.root, "--links", "markdown")
        self.run_("extract", self.pdf, "--kb", self.root)
        self.save(paper())
        self.assertIn("](../%E8%AE%BA%E6%96%87%E5%8E%9F%E6%96%87/widgets%20%28v1%29.pdf#page=3)", self.note().read_text(encoding="utf-8"))

    def test_damaged_markers_are_not_overwritten(self):
        self.run_("extract", self.pdf, "--kb", self.root)
        self.save(paper())
        n = self.note()
        n.write_text(n.read_text(encoding="utf-8").replace(pk.END, ""), encoding="utf-8")
        before = n.read_bytes()
        self.assertIn("没有写入", self.save(paper(), 1))
        self.assertEqual(n.read_bytes(), before)

    def test_init_keeps_existing_files(self):
        (self.root / "AGENTS.md").write_text("mine", encoding="utf-8")
        self.run_("init", "--kb", self.root)
        self.assertEqual((self.root / "AGENTS.md").read_text(encoding="utf-8"), "mine")

    def test_copy_in_keeps_source(self):
        src = self.root.parent / "outside.pdf"
        src.write_bytes(b"%PDF other")
        self.run_("extract", src, "--kb", self.root, "--copy-in")
        self.assertTrue(src.exists() and (self.root / "论文原文" / "outside.pdf").exists())


class Checks(Base):
    def setUp(self):
        super().setUp()
        self.run_("extract", self.pdf, "--kb", self.root)

    def test_invented_evidence_is_rejected(self):
        out = self.save(paper(findings=[item("利润翻倍。", 3, "Widgets doubled the profit of all firms")]), 2)
        self.assertIn("在论文里找不到", out)
        self.assertEqual(list((self.root / "文献笔记").glob("*.md")), [])

    def test_allow_unverified_marks_note(self):
        self.save(paper(findings=[item("利润翻倍。", 3, "Widgets doubled the profit of all firms")]), 0, "--allow-unverified")
        self.assertIn("未核对到原文", self.note().read_text(encoding="utf-8"))

    def test_wrong_number_is_flagged(self):
        self.assertIn("99.9", self.save(paper(findings=[item("提高 99.9%。", 3, "Widgets raise output by 12.5 percent")])))

    def test_evidence_across_pages_and_ellipsis(self):
        self.save(paper(design=[item("跨页。", 2, "The sentence continues on the following page")],
                        model=[item("省略。", 2, "Our final sample ... from 2010 to 2020")]))

    def test_required_fields(self):
        out = self.save(paper(title="", authors=[], findings=[]), 2)
        for k in ("title", "authors", "findings"):
            self.assertIn(k, out)


class Zotero(Base):
    def test_lookup_is_read_only(self):
        z = self.root.parent / "Zotero"
        z.mkdir()
        c = sqlite3.connect(z / "zotero.sqlite")
        c.executescript("""
        CREATE TABLE items(itemID, key); CREATE TABLE deletedItems(itemID);
        CREATE TABLE itemAttachments(itemID, parentItemID, path);
        CREATE TABLE itemData(itemID, fieldID, valueID); CREATE TABLE itemDataValues(valueID, value);
        CREATE TABLE fields(fieldID, fieldName); CREATE TABLE creators(creatorID, firstName, lastName);
        CREATE TABLE creatorTypes(creatorTypeID, creatorType);
        CREATE TABLE itemCreators(itemID, creatorID, creatorTypeID, orderIndex);
        INSERT INTO items VALUES(1,'PARENT01'),(2,'ATTACH01');
        INSERT INTO fields VALUES(1,'title'),(2,'date'),(3,'publicationTitle');
        INSERT INTO itemDataValues VALUES(1,'A Study of Widgets'),(2,'2024-05-01'),(3,'Journal of Widgets');
        INSERT INTO itemData VALUES(1,1,1),(1,2,2),(1,3,3);
        INSERT INTO creatorTypes VALUES(1,'author'); INSERT INTO creators VALUES(1,'Ada','Lovelace'),(2,'','陈一');
        INSERT INTO itemCreators VALUES(1,1,1,0),(1,2,1,1);
        """)
        c.execute("INSERT INTO itemAttachments VALUES(2,1,?)", (str(self.pdf),))
        c.commit()
        c.close()
        before = (z / "zotero.sqlite").read_bytes()
        self.run_("init", "--kb", self.root, "--zotero", z)
        self.assertIn("Ada Lovelace", self.run_("extract", self.pdf, "--kb", self.root))
        self.save(paper())
        self.assertIn("zotero://select/library/items/PARENT01", self.note().read_text(encoding="utf-8"))
        self.assertEqual((z / "zotero.sqlite").read_bytes(), before)
        self.assertEqual([p.name for p in z.iterdir()], ["zotero.sqlite"])


class MinerU(unittest.TestCase):
    def setUp(self):
        self.old = pk.run_mineru, pk.shutil.which
        pk.shutil.which = lambda n: "/x/" + n

    def tearDown(self):
        pk.run_mineru, pk.shutil.which = self.old

    def fake(self, *replies):
        self.calls, it = [], iter(replies)

        def run(args):
            self.calls.append(args)
            return next(it)
        pk.run_mineru = run

    def test_pages_and_continuation(self):
        self.fake(
            {"content": {"content": "<!-- page 1 of 2 -->\nA", "tier": "standard", "truncated": True, "next_request": {"page_range": "1-2", "after": "cur"}}},
            {"content": {"content": "B\n<!-- page 2 of 2 -->\nC", "tier": "standard", "truncated": False, "next_request": None}})
        pages, method = pk.mineru_extract(Path("a.pdf"), "local", 1)
        self.assertEqual((pages[2], method), ("C", "mineru-standard"))
        self.assertIn("cur", self.calls[1])
        self.assertNotIn("--remote", sum(self.calls, []))

    def test_never_goes_remote_by_itself(self):
        self.fake({"error": {"code": "quality_tier_unavailable", "message": "m"}, "content": None})
        with self.assertRaises(pk.Stop) as e:
            pk.mineru_extract(Path("a.pdf"), "local", 1)
        self.assertEqual((e.exception.code, len(self.calls)), (3, 1))

    def test_timeout(self):
        self.fake({"error": {"code": "parse_wait_timeout", "message": "m"}, "content": None})
        with self.assertRaises(pk.Stop) as e:
            pk.mineru_extract(Path("a.pdf"), "local", 1)
        self.assertEqual(e.exception.code, 4)


class Package(unittest.TestCase):
    def test_manifests_agree(self):
        base = ROOT / "plugins" / "paper-first-read"
        v = {json.loads((base / d / "plugin.json").read_text(encoding="utf-8"))["version"] for d in (".claude-plugin", ".codex-plugin")}
        dsh = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(v | {dsh["version"]}, {pk.VERSION})
        # DeepSeek Harness refuses a package without this declaration.
        self.assertTrue((ROOT / dsh["dsh"]["bundle"]["patch"]).exists() and (ROOT / dsh["main"]).exists())
        for f in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
            json.loads((ROOT / f).read_text(encoding="utf-8"))
        head = (SKILL / "SKILL.md").read_text(encoding="utf-8").split("---")[1]
        desc = head.split("description:")[1].strip()
        self.assertLessEqual(len(desc), 1024)
        self.assertNotIn(": ", desc)

    def test_installer(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / ".codex").mkdir()
            env = dict(os.environ, HOME=t, USERPROFILE=t)
            for _ in range(2):
                subprocess.run([sys.executable, str(ROOT / "install.py")], env=env, check=True, capture_output=True)
            self.assertTrue((Path(t) / ".agents/skills/paper-first-read/SKILL.md").exists())
            self.assertFalse((Path(t) / ".claude").exists())
            self.assertEqual(len(list((Path(t) / ".agents/skills").iterdir())), 1)
            self.assertEqual(len(list((Path(t) / ".paper-first-read-backup").iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
