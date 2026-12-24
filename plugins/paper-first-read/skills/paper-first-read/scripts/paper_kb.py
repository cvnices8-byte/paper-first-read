#!/usr/bin/env python3
"""paper-first-read: turn paper PDFs into checked notes and linked knowledge cards.

Standard library only. PDF parsing is delegated to the MinerU CLI (>=4.0,<5).

Exit codes
  0  done
  1  bad input / environment problem (message says what to fix)
  2  extraction JSON failed validation (fix the JSON, run `save` again)
  3  the user has to choose how to parse this PDF
  4  MinerU is still parsing (run the same command again)
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

VERSION = "0.2.0"
STATE = ".paper-first-read"
BEGIN = "<!-- PFR:BEGIN 自动生成区：重新拆解会覆盖这里，个人笔记请写在下方 -->"
END = "<!-- PFR:END -->"
INDEX_MARK = "<!-- PFR:INDEX 自动生成，请勿手改 -->"
SECTIONS = [
    ("research_question", "研究问题"),
    ("design", "方法与研究设计"),
    ("data_sample", "数据与样本"),
    ("model", "模型"),
    ("findings", "主要发现"),
    ("limitations", "作者自述的局限"),
]
# Deep reading: every item in these sections carries page + evidence, like the first read.
DEEP_SECTIONS = [
    ("thesis", "核心主张", ()),
    ("argument", "论证链", ("assumption",)),
    ("variables", "变量与测量", ("name",)),
    ("equations", "公式与模型", ("latex",)),
    ("identification", "识别与推断", ()),
    ("replication", "复现要点", ()),
    ("figures", "图表解读", ("label", "supports")),
]
CARD_TYPES = {"concept": "概念", "method": "方法", "data": "变量与数据", "debate": "争议"}
SYNTH_KINDS = ("一致", "分歧", "空白")
EMPTY = {"limitations": "作者未在文中明确说明局限。"}
MAX_EVIDENCE = 300
MIN_EVIDENCE = 8


class Stop(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- basics
def say(*a):
    print(*a)


def write_text(path, text):
    """Write through a temporary file so an interruption never truncates a note."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".pfr-tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def write_json(path, data):
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        raise Stop(f"{path} 不是合法的 JSON：第 {e.lineno} 行第 {e.colno} 列，{e.msg}", 2)


def user_config():
    return Path(os.environ.get("PFR_USER_CONFIG") or Path.home() / ".paper-first-read.json")


def find_kb(arg):
    if arg or os.environ.get("PAPER_KB"):
        kb = Path(arg or os.environ["PAPER_KB"]).expanduser().resolve()
        if not (kb / STATE / "config.json").exists():
            raise Stop(f"{kb} 还没有初始化。先运行：init --kb \"{kb}\"")
        return kb
    here = Path.cwd().resolve()
    for d in [here, *here.parents]:
        if (d / STATE / "config.json").exists():
            return d
    kb = (read_json(user_config(), {}) or {}).get("kb")
    if kb and (Path(kb) / STATE / "config.json").exists():
        return Path(kb)
    raise Stop("找不到知识库。先问用户知识库文件夹在哪里，再运行：init --kb <文件夹>")


class KB:
    def __init__(self, root):
        self.root = Path(root)
        self.dir = self.root / STATE
        self.config = read_json(self.dir / "config.json", {}) or {}
        self.state = read_json(self.dir / "state.json", {}) or {}
        self.state.setdefault("papers", {})
        self.state.setdefault("hashes", {})

    def save_state(self):
        write_json(self.dir / "state.json", self.state)

    def resolve(self, p):
        p = Path(p).expanduser()
        return p if p.is_absolute() else self.root / p

    @property
    def notes(self):
        return self.resolve(self.config.get("notes_dir", "文献笔记"))

    @property
    def deep_notes(self):
        return self.resolve(self.config.get("deep_dir", "精读笔记"))

    @property
    def cards(self):
        return self.resolve(self.config.get("cards_dir", "知识卡片"))

    @property
    def pdf_dirs(self):
        return [self.resolve(p) for p in self.config.get("pdf_dirs", ["论文原文"])]

    def rel(self, p):
        try:
            return Path(os.path.abspath(p)).relative_to(os.path.abspath(self.root)).as_posix()
        except ValueError:
            return str(p)

    def sha(self, p):
        p = Path(p)
        st = p.stat()
        key, sig = self.rel(p), [st.st_size, int(st.st_mtime)]
        hit = self.state["hashes"].get(key)
        if hit and hit[0] == sig:
            return hit[1]
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        self.state["hashes"][key] = [sig, h.hexdigest()]
        return h.hexdigest()

    def cache(self, sha):
        return self.dir / "cache" / sha[:16]


# ---------------------------------------------------------------- init / doctor
AGENTS_MD = """# 论文知识库

这个文件夹用 `paper-first-read` 技能管理论文。

- 每次在这里开始对话时，先用该技能检查有没有新论文（`pending`）。有就告诉用户篇数；用户说要处理时，逐篇完成初读拆解并存入知识库。
- 用户给出或导入一篇论文时，直接走完整流程：提取 → 拆解 → 核对 → 保存，不必再问要不要开始。
- 用户说“精读”，或把笔记的 `status` 改成“待精读”时，用该技能的精读流程（`pending --deep` 会列出这些论文）。
- 笔记里的“我的笔记”“我的思考”“我的理解”属于用户，不要改动。
"""

BASE = """filters:
  and:
    - file.inFolder({notes})
    - file.ext == "md"
properties:
  note.title:
    displayName: 题目
  note.authors:
    displayName: 作者
  note.year:
    displayName: 年份
  note.venue:
    displayName: 期刊/会议
  note.summary:
    displayName: 一句话概括
  note.status:
    displayName: 状态
views:
  - type: table
    name: 全部论文
    order:
      - file.name
      - authors
      - year
      - venue
      - summary
      - status
    sort:
      - property: year
        direction: DESC
"""


def cmd_init(a):
    root = Path(a.kb).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    cfg_path = root / STATE / "config.json"
    cfg = read_json(cfg_path, {}) or {}
    cfg.setdefault("notes_dir", "文献笔记")
    cfg.setdefault("pdf_dirs", ["论文原文"])
    cfg.setdefault("engine", "local")
    cfg.setdefault("links", "wikilink")
    if a.notes_dir:
        cfg["notes_dir"] = a.notes_dir
    if a.pdf_dir:
        cfg["pdf_dirs"] = a.pdf_dir
    if a.engine:
        cfg["engine"] = a.engine
    if a.links:
        cfg["links"] = a.links
    if a.zotero:
        z = Path(a.zotero).expanduser().resolve()
        if not (z / "zotero.sqlite").exists():
            raise Stop(f"{z} 里没有 zotero.sqlite，请确认这是 Zotero 的数据文件夹。")
        cfg["zotero_dir"] = str(z)
    write_json(cfg_path, cfg)
    kb = KB(root)
    kb.notes.mkdir(parents=True, exist_ok=True)
    for d in kb.pdf_dirs:
        if not d.exists():
            d.mkdir(parents=True)
    made = []
    for name, text in [
        ("AGENTS.md", AGENTS_MD),
        ("CLAUDE.md", "@AGENTS.md\n"),
        ("论文库.base", BASE.format(notes=json.dumps(cfg["notes_dir"], ensure_ascii=False))),
    ]:
        if (root / name).exists():
            say(f"已存在，未改动：{name}")
        else:
            write_text(root / name, text)
            made.append(name)
    if not a.no_default:
        write_json(user_config(), {"kb": str(root)})
    say(f"知识库已就绪：{root}")
    say(f"  论文 PDF：{', '.join(cfg['pdf_dirs'])}    笔记：{cfg['notes_dir']}")
    say(f"  解析方式：{cfg['engine']}    Zotero：{cfg.get('zotero_dir', '未连接')}")
    if made:
        say("  新建：" + "、".join(made))


def find_exe(name):
    """Desktop apps often start with a short PATH, so look in the usual install folders too."""
    found = shutil.which(name)
    if found:
        return found
    for d in (Path.home() / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if (d / name).is_file() and os.access(d / name, os.X_OK):
            return str(d / name)
    return None


def mineru_version():
    exe = find_exe("mineru")
    if not exe:
        return None
    r = subprocess.run([exe, "version", "--json"], capture_output=True, text=True, encoding="utf-8")
    try:
        return json.loads(r.stdout)["mineru_version"]
    except (ValueError, KeyError):
        return "unknown"


def cmd_doctor(a):
    say(f"paper-first-read {VERSION} · Python {sys.version.split()[0]}")
    v = mineru_version()
    if v is None:
        say("MinerU：未安装。经用户同意后安装：uv tool install --python 3.12 \"mineru>=4.0,<5\"")
    elif not v.startswith("4."):
        say(f"MinerU：{v}，需要 4.x。升级前先征得用户同意。")
    else:
        say(f"MinerU：{v}")
        r = subprocess.run([find_exe("mineru"), "server", "status", "--json"], capture_output=True, text=True, encoding="utf-8")
        try:
            d = json.loads(r.stdout)
            tiers = d.get("parse_server", {}).get("local", {}).get("supported_tiers") or []
            say(f"  后台服务：{'运行中' if d.get('running') else '未运行（提取时会自动启动）'}")
            say(f"  本地可用档位：{'、'.join(tiers) if tiers else '尚未配置（见 references/mineru.md）'}")
        except ValueError:
            say("  后台服务：未运行（提取时会自动启动）")
    say(f"文本层备用工具 pdftotext：{'有' if find_exe('pdftotext') else '无'}")
    try:
        kb = KB(find_kb(a.kb))
        say(f"知识库：{kb.root}")
        say(f"  已拆解 {len(kb.state['papers'])} 篇；解析方式 {kb.config.get('engine')}；Zotero {kb.config.get('zotero_dir', '未连接')}")
    except Stop as e:
        say(f"知识库：{e}")


# ---------------------------------------------------------------- pending
def iter_pdfs(kb):
    seen = set()
    for d in kb.pdf_dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if p.suffix.lower() == ".pdf" and p.is_file() and not p.name.startswith("."):
                if p.resolve() not in seen:
                    seen.add(p.resolve())
                    yield p


def front_value(front, key):
    line = front.get(key, "")
    v = line.split(":", 1)[1].strip() if ":" in line else ""
    return v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v


def cmd_pending(a):
    kb = KB(find_kb(a.kb))
    if a.deep:
        want = []
        for sha, p in kb.state["papers"].items():
            note = find_note(kb, sha)
            if note and front_value(split_front(note.read_text(encoding="utf-8"))[0], "status") == "待精读":
                want.append((p["title"], str(kb.resolve(p["pdf"])), bool(p.get("deep"))))
        if a.json:
            say(json.dumps([{"title": t, "pdf": f, "has_deep_note": x} for t, f, x in want], ensure_ascii=False, indent=2))
            return
        say(f"标为“待精读”的有 {len(want)} 篇。" + ("" if want else "在笔记属性里把 status 改成“待精读”，或直接告诉我要精读哪篇。"))
        for t, f, x in want:
            say(f"  {t}{'（已有精读笔记，会更新）' if x else ''}\n    {f}")
        return
    todo, dup, done, by = [], [], 0, {}
    for p in iter_pdfs(kb):
        s = kb.sha(p)
        if s in kb.state["papers"]:
            done += 1
        elif s in by:
            dup.append((p, by[s]))
        else:
            by[s] = p
            todo.append(p)
    kb.save_state()
    if a.json:
        say(json.dumps({"done": done, "pending": [str(p) for p in todo]}, ensure_ascii=False, indent=2))
        return
    say(f"已拆解 {done} 篇，待拆解 {len(todo)} 篇。")
    for p in todo[: a.limit]:
        say(f"  {p}")
    if len(todo) > a.limit:
        say(f"  ……还有 {len(todo) - a.limit} 篇（用 --limit 调整）")
    for p, q in dup[:10]:
        say(f"  内容重复，已跳过：{p.name} = {q.name}")


# ---------------------------------------------------------------- Zotero (read only)
def zotero_lookup(kb, pdf):
    zdir = kb.config.get("zotero_dir")
    if not zdir or not (Path(zdir) / "zotero.sqlite").exists():
        return None
    tmp = Path(tempfile.mkdtemp(prefix="pfr-"))
    try:
        # Work on a copy: Zotero may hold a lock, and this tool must never write to it.
        for n in ("zotero.sqlite", "zotero.sqlite-wal"):
            if (Path(zdir) / n).exists():
                shutil.copyfile(Path(zdir) / n, tmp / n)
        con = sqlite3.connect(tmp / "zotero.sqlite")
        try:
            rows = con.execute(
                "SELECT a.parentItemID, a.path, i.key, p.key FROM itemAttachments a "
                "JOIN items i ON i.itemID=a.itemID JOIN items p ON p.itemID=a.parentItemID "
                "WHERE a.path IS NOT NULL AND a.itemID NOT IN (SELECT itemID FROM deletedItems) "
                "AND a.parentItemID NOT IN (SELECT itemID FROM deletedItems)"
            ).fetchall()
            nfc = lambda s: unicodedata.normalize("NFC", s)
            exact, same_name = [], []
            for parent, path, akey, pkey in rows:
                name = nfc(re.split(r"[/\\:]", path)[-1])
                real = Path(zdir) / "storage" / akey / path[8:] if path.startswith("storage:") else Path(path)
                if real.exists() and os.path.samefile(real, pdf):
                    exact.append((parent, akey, pkey))
                elif name == nfc(pdf.name):
                    same_name.append((parent, akey, pkey))
            hit = exact or same_name
            if len({h[0] for h in hit}) != 1:
                return None
            parent, akey, pkey = hit[0]
            f = dict(con.execute(
                "SELECT f.fieldName, v.value FROM itemData d JOIN itemDataValues v USING(valueID) "
                "JOIN fields f USING(fieldID) WHERE d.itemID=?", (parent,)).fetchall())
            authors = []
            for last, first in con.execute(
                "SELECT c.lastName, c.firstName FROM itemCreators ic JOIN creators c USING(creatorID) "
                "JOIN creatorTypes t USING(creatorTypeID) WHERE ic.itemID=? AND t.creatorType='author' "
                "ORDER BY ic.orderIndex", (parent,)):
                cjk = re.search(r"[\u4e00-\u9fff]", last or "")
                authors.append((last + (first or "")) if cjk else " ".join(x for x in (first, last) if x))
            y = re.search(r"\d{4}", f.get("date", ""))
            return {
                "title": f.get("title", ""), "authors": authors, "year": y.group(0) if y else "",
                "venue": f.get("publicationTitle") or f.get("proceedingsTitle") or f.get("repository") or f.get("publisher") or "",
                "volume": f.get("volume", ""), "issue": f.get("issue", ""), "pages": f.get("pages", ""),
                "doi": f.get("DOI", ""), "item_key": pkey, "attachment_key": akey,
            }
        finally:
            con.close()
    except sqlite3.Error as e:
        say(f"提示：读取 Zotero 失败（{e}），这次不使用 Zotero 信息。")
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- extraction
CHOICES = """这篇 PDF 需要用户选择解析方式（不要替用户决定）：
  A. 本地高质量解析（推荐，文件不离开电脑）：需先配置 MinerU 本地模型，约 0.8–2 GB。步骤见 references/mineru.md
  B. MinerU 官方云端解析：会把 PDF 上传到 mineru.net。同意后运行：extract <pdf> --engine remote
  C. 快速文本层提取（--engine flash 或 --engine text）：表格、公式和双栏顺序可能出错，扫描件不可用
选定后可用 init --kb <知识库> --engine <local|remote|flash|text> 设为默认。"""


def run_mineru(args):
    r = subprocess.run([find_exe("mineru"), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise Stop("MinerU 没有返回可读取的结果：" + (r.stderr or r.stdout or "无输出").strip()[-400:])


def mineru_extract(pdf, engine, wait):
    if not find_exe("mineru"):
        raise Stop("没有找到 MinerU。\n" + CHOICES + "\n安装方法见 references/mineru.md，安装前先征得用户同意。", 3)
    base = ["parse", str(pdf), "--json", "--limit", "200000", "--wait", str(wait)]
    if engine == "remote":
        base.append("--remote")
    if engine == "flash":
        base += ["--tier", "flash"]
    is_pdf = pdf.suffix.lower() == ".pdf"
    extra, parts, tier, started = (["--pages", "all"] if is_pdf else []), [], "", False
    for _ in range(500):
        d = run_mineru(base + extra)
        err = d.get("error") or {}
        code = err.get("code")
        if code == "server_not_running" and not started:
            subprocess.run([find_exe("mineru"), "server", "start"], capture_output=True)
            started = True
            continue
        if code == "parse_wait_timeout" or (not code and d.get("content") is None):
            raise Stop("MinerU 仍在解析，稍后再运行同一条命令即可（进度会保留）。", 4)
        if code in ("quality_tier_unavailable", "no_engine", "parse_server_unavailable", "engine_unavailable", "remote_not_allowed"):
            raise Stop(f"MinerU：{err.get('message')}\n{CHOICES}", 3)
        if code:
            raise Stop(f"MinerU 解析失败（{code}）：{err.get('message')}")
        c = d["content"]
        tier = c.get("tier") or tier
        parts.append(c["content"])
        n = c.get("next_request") or {}
        if not c.get("truncated") or not (n.get("after") or n.get("page_range")):
            break
        extra = (["--pages", n["page_range"]] if n.get("page_range") and is_pdf else []) + (["--after", n["after"]] if n.get("after") else [])
    else:
        raise Stop("MinerU 返回的分页没有结束，已停止。")
    return split_pages("\n\n".join(parts)), f"mineru-{tier or engine}" + ("-remote" if engine == "remote" else "")


def split_pages(text):
    pages, cur = {}, 1
    for i, chunk in enumerate(re.split(r"<!--\s*page\s+(\d+)\s+of\s+\d+\s*-->", text)):
        if i % 2:
            cur = int(chunk)
        elif chunk.strip():
            pages[cur] = (pages.get(cur, "") + "\n\n" + chunk.strip()).strip()
    return pages


def text_extract(pdf):
    if not find_exe("pdftotext"):
        raise Stop("没有 pdftotext，无法提取文本层。请改用 MinerU。\n" + CHOICES, 3)
    r = subprocess.run([find_exe("pdftotext"), "-enc", "UTF-8", str(pdf), "-"], capture_output=True)
    if r.returncode:
        raise Stop("pdftotext 读取失败：" + r.stderr.decode("utf-8", "replace").strip()[-300:])
    pages = r.stdout.decode("utf-8", "replace").split("\f")
    return {i + 1: t.strip() for i, t in enumerate(pages) if t.strip()}, "pdf-text-layer"


def cmd_extract(a):
    kb = KB(find_kb(a.kb))
    pdf = Path(os.path.abspath(Path(a.pdf).expanduser()))
    if not pdf.is_file():
        raise Stop(f"找不到文件：{pdf}")
    if a.copy_in:
        dest = kb.pdf_dirs[0] / pdf.name
        if dest.exists() and kb.sha(dest) != kb.sha(pdf):
            raise Stop(f"知识库里已有同名但内容不同的文件：{dest}。请先改名。")
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pdf, dest)
            say(f"已复制到知识库：{kb.rel(dest)}（原文件未动）")
        pdf = dest
    sha = kb.sha(pdf)
    kb.save_state()
    known = kb.state["papers"].get(sha)
    if known and not a.force:
        say(f"这篇已经拆解过：{known['note']}\n要重新拆解请加 --force。")
    cache = kb.cache(sha)
    meta = read_json(cache / "meta.json")
    engine = a.engine or kb.config.get("engine", "local")
    if not meta or a.force or (a.engine and meta.get("engine") != a.engine):
        pages, method = text_extract(pdf) if engine == "text" else mineru_extract(pdf, engine, a.wait)
        chars = sum(len(re.sub(r"!\[[^\]]*\]\([^)]*\)|\s", "", t)) for t in pages.values())
        if chars < 200 * max(1, len(pages)) and chars < 3000:
            raise Stop(f"只提取到 {chars} 个字符，很可能是扫描件，需要 OCR。\n{CHOICES}", 3)
        body = "\n\n".join(f"<!-- page: {n} -->\n\n{t}" for n, t in sorted(pages.items()))
        write_text(cache / "paper.md", body + "\n")
        meta = {"pdf": str(pdf), "sha256": sha, "engine": engine, "method": method, "pages": max(pages), "chars": chars}
    meta["pdf"] = str(pdf)
    meta["zotero"] = zotero_lookup(kb, pdf)
    write_json(cache / "meta.json", meta)
    template = {
        "title": "", "title_zh": "", "authors": [], "year": "", "venue": "", "doi": "",
        "paper_type": "", "summary": "", "tags": [],
        **{k: [{"text": "", "page": 0, "evidence": ""}] for k, _ in SECTIONS},
    }
    ex = cache / "extraction.json"
    if known and ex.exists() and not (cache / "extraction.saved.json").exists():
        shutil.copyfile(ex, cache / "extraction.saved.json")  # knowledge bases made by 0.1
    if not ex.exists() or a.force:
        write_json(ex, template)
    say(f"提取完成：{meta['pages']} 页，{meta['chars']} 字符，方式 {meta['method']}")
    if meta["method"] in ("mineru-flash", "pdf-text-layer"):
        say("注意：这是快速提取，表格和公式可能不完整；引用数字前要核对 PDF。")
    if meta["zotero"]:
        z = meta["zotero"]
        say("Zotero 题录（先与论文首页核对，一致再采用）：")
        say(json.dumps({k: v for k, v in z.items() if v and not k.endswith("_key")}, ensure_ascii=False))
    say(f"全文：{cache / 'paper.md'}")
    say(f"填写：{ex}")
    say(f"保存：save \"{pdf}\"")


# ---------------------------------------------------------------- validation
def squash(s):
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"</?[a-zA-Z][^>]*>", " ", s)
    return "".join(ch for ch in s.casefold() if ch.isalnum())


def load_pages(cache):
    f = cache / "paper.md"
    if not f.exists():
        raise Stop("还没有提取全文，请先运行 extract。")
    pages = {}
    for i, chunk in enumerate(re.split(r"<!-- page: (\d+) -->", f.read_text(encoding="utf-8"))):
        if i == 0:
            continue
        if i % 2:
            cur = int(chunk)
        else:
            pages[cur] = chunk
    return pages


def locate(evidence, page, flat):
    """Return the page holding every fragment of the evidence, preferring `page`."""
    frags = [squash(x) for x in re.split(r"\.{3,}|…+", evidence)]
    frags = [f for f in frags if f]
    if not frags or max(map(len, frags)) < MIN_EVIDENCE:
        return None
    order = sorted(flat, key=lambda p: (abs(p - page), p))
    for p in order:
        near = flat[p] + flat.get(p + 1, "")
        if all(f in near for f in frags):
            # A sentence may run over the page break: report the page it starts on.
            return p if frags[0] in flat[p] or frags[0] not in flat.get(p + 1, "") else p + 1
    return None


def numbers(s):
    s = re.sub(r"(?<=\d),(?=\d{3})", "", unicodedata.normalize("NFKC", s))
    return {n for n in re.findall(r"\d+(?:\.\d+)?", s) if len(n.replace(".", "")) >= 2}


def check_items(items, key, flat, raw_numbers, allow, errors, warns, extra=()):
    """Check page + evidence of each item; returns the cleaned list."""
    if items is None:
        return []
    if not isinstance(items, list):
        errors.append(f"{key} 必须是数组")
        return []
    kept = []
    for i, it in enumerate(items, 1):
        where = f"{key}[{i}]"
        if not isinstance(it, dict):
            errors.append(f"{where} 必须是 {{text, page, evidence}}")
            continue
        text, ev = str(it.get("text") or "").strip(), str(it.get("evidence") or "").strip()
        more = {k: str(it.get(k) or "").strip() for k in extra}
        if not text and not ev and not any(more.values()):
            continue
        if not text:
            errors.append(f"{where} 缺少 text")
            continue
        try:
            page = int(it.get("page") or 0)
        except (TypeError, ValueError):
            page = 0
        item = {"text": text, "page": page, "evidence": ev, "verified": False, **more}
        if len(ev) > MAX_EVIDENCE:
            errors.append(f"{where} 的 evidence 太长（{len(ev)} 字符），只摘最关键的一句，不超过 {MAX_EVIDENCE}")
        found = locate(ev, page, flat) if ev else None
        if found:
            item["verified"] = True
            if found != page:
                warns.append(f"{where} 页码由 {page} 更正为 {found}")
                item["page"] = found
        else:
            msg = f"{where} 的 evidence 在论文里找不到：{ev[:60]!r}" if ev else f"{where} 缺少 evidence（从论文原样摘录的一句话）"
            (warns if allow else errors).append(msg)
        odd = sorted(n for n in numbers(text) if n not in raw_numbers)
        if odd:
            warns.append(f"{where} 里的数字没有在论文中原样出现，请核对（换算或四舍五入除外）：{', '.join(odd)}")
        kept.append(item)
    return kept


def validate(d, pages, allow):
    errors, warns = [], []
    if not isinstance(d, dict):
        return ["顶层必须是一个 JSON 对象"], warns
    for k in ("title", "title_zh", "year", "venue", "doi", "paper_type", "summary"):
        d[k] = str(d.get(k) or "").strip()
    if not d["title"]:
        errors.append("title 不能为空")
    if not d["summary"]:
        errors.append("summary 不能为空：用一句话概括研究了什么、发现了什么")
    for k in ("authors", "tags"):
        v = d.get(k) or []
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            errors.append(f"{k} 必须是字符串数组")
            v = []
        d[k] = [x.strip() for x in v if x.strip()]
    if not d["authors"]:
        errors.append("authors 不能为空")
    if d["year"] and not re.fullmatch(r"(1[89]|20)\d\d", d["year"]):
        errors.append(f"year 应为四位年份，现在是 {d['year']!r}")
    d["doi"] = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", d["doi"], flags=re.I)
    if d["doi"] and not re.match(r"10\.\d{4,9}/\S+$", d["doi"]):
        errors.append(f"doi 格式不对：{d['doi']}")
    flat = {n: squash(t) for n, t in pages.items()}
    whole = "".join(flat[n] for n in sorted(flat))
    head = "".join(flat[n] for n in sorted(flat)[:3])
    if d["title"] and squash(d["title"]) not in head:
        warns.append("题目没有在前 3 页原样出现：确认题录和 PDF 是同一篇论文")
    if d["doi"] and squash(d["doi"]) not in whole:
        warns.append("DOI 没有出现在正文里：确认来自 Zotero 或出版页面，不能凭记忆填写")
    raw_numbers = numbers("\n".join(pages.values()))
    for key, label in SECTIONS:
        d[key] = check_items(d.get(key), key, flat, raw_numbers, allow, errors, warns)
    for key, label in SECTIONS[:1] + SECTIONS[4:5]:
        if not d.get(key):
            errors.append(f"{key}（{label}）至少要有一条")
    return errors, warns


# ---------------------------------------------------------------- note rendering

def yaml_value(v):
    if isinstance(v, list):
        return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in v) + "]"
    if isinstance(v, int):
        return str(v)
    return json.dumps(v, ensure_ascii=False)


def split_front(text):
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n?", text, re.S)
    if not m:
        return {}, text
    blocks, key = {}, None
    for line in m.group(1).splitlines():
        k = re.match(r"([^\s:#][^:]*):", line)
        if k:
            key = k.group(1).strip()
            blocks[key] = line
        elif key:
            blocks[key] += "\n" + line
    return blocks, text[m.end():]


def pdf_link(kb, pdf, page, label, note):
    outside = os.path.isabs(kb.rel(pdf))
    if kb.config.get("links") == "markdown" or outside:
        if outside:
            url = Path(pdf).resolve().as_uri()
        else:
            from urllib.parse import quote
            url = quote(os.path.relpath(pdf, note.parent).replace(os.sep, "/"))
        return f"[{label}]({url}{'#page=%d' % page if page else ''})"
    return f"[[{kb.rel(pdf)}{'#page=%d' % page if page else ''}|{label}]]"


def note_link(kb, target, label, note):
    """Link from `note` to another file of the knowledge base (`target` is relative to its root)."""
    if kb.config.get("links") == "markdown":
        from urllib.parse import quote
        return f"[{label}]({quote(os.path.relpath(kb.root / target, note.parent).replace(os.sep, '/'))})"
    return f"[[{target[:-3] if target.endswith('.md') else target}|{label}]]"


def merge_note(note, vals, auto, heading, user_heading, defaults=None, sticky=(), forced=None):
    """Create a note, or replace only its generated part. Everything the user wrote is kept."""
    front, body = {}, None
    if note.exists():
        front, body = split_front(note.read_text(encoding="utf-8"))
        if body.count(BEGIN) != 1 or body.count(END) != 1 or body.index(BEGIN) > body.index(END):
            raise Stop(f"{note} 里的自动生成标记被改动过，为避免覆盖你的内容，没有写入。")
    lines = [front[k] if k in sticky and k in front else f"{k}: {yaml_value(v)}" for k, v in vals.items() if v != "" and v != []]
    keep = {k: v for k, v in front.items() if k not in vals}
    for k, v in (defaults or {}).items():
        keep.setdefault(k, f"{k}: {yaml_value(v)}")
    for k, v in (forced or {}).items():
        keep[k] = f"{k}: {yaml_value(v)}"
    head = "---\n" + "\n".join(lines + list(keep.values())) + "\n---\n"
    if body is None:
        text = f"{head}\n# {one_line(heading)}\n\n{auto}\n\n## {user_heading}\n\n"
    else:
        i, j = body.index(BEGIN), body.index(END) + len(END)
        text = head + body[:i] + auto + body[j:]
    write_text(note, text)
    return body is not None


def find_marked(folder, key, value):
    """Find a note by an id in its properties, so notes the user moved or renamed are still found."""
    if folder.is_dir():
        for p in sorted(folder.rglob("*.md")):
            try:
                if front_value(split_front(p.read_text(encoding="utf-8"))[0], key) == value:
                    return p
            except (OSError, UnicodeDecodeError):
                continue
    return None


def find_note(kb, sha, deep=False):
    rel = kb.state["papers"].get(sha, {}).get("deep" if deep else "note")
    if rel and (kb.root / rel).exists():
        return kb.root / rel
    return find_marked(kb.deep_notes if deep else kb.notes, "pdf_sha256", sha)


def free_path(path):
    base, i = path, 2
    while path.exists():
        path = base.with_name(f"{base.stem} ({i}).md")
        i += 1
    return path


def safe_name(s, limit=180):
    s = re.sub(r"[\\/:*?\"<>|#^\[\]\x00-\x1f]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    while len(s.encode("utf-8")) > limit:
        s = s[:-1]
    return s.strip(" .")


def one_line(s):
    return re.sub(r"\s+", " ", s).strip()


def cell(s):
    return one_line(str(s)).replace("|", "\\|") or "—"


def render(kb, d, meta, note):
    z, pdf = meta.get("zotero") or {}, Path(meta["pdf"])
    vol = z.get("volume", "") + (f"({z['issue']})" if z.get("issue") else "")
    detail = ", ".join(x for x in (vol, z.get("pages", "")) if x)
    links = [pdf_link(kb, pdf, 0, "PDF", note)]
    if z.get("item_key"):
        links.append(f"[Zotero 条目](zotero://select/library/items/{z['item_key']})")
        links.append(f"[在 Zotero 中阅读](zotero://open-pdf/library/items/{z['attachment_key']})")
    out = [BEGIN, "", "> [!summary] 一句话概括", f"> {one_line(d['summary'])}", "",
           "| 项目 | 内容 |", "|---|---|", f"| 题目 | {cell(d['title'])} |"]
    if d["title_zh"]:
        out.append(f"| 中文题目 | {cell(d['title_zh'])} |")
    out += [f"| 作者 | {cell('；'.join(d['authors']))} |",
            f"| 期刊/会议 | {cell(d['venue'])}{'，' + cell(detail) if detail else ''} |",
            f"| 年份 | {cell(d['year'])} |"]
    if d["doi"]:
        out.append(f"| DOI | [{cell(d['doi'])}](https://doi.org/{d['doi']}) |")
    if d["paper_type"]:
        out.append(f"| 类型 | {cell(d['paper_type'])} |")
    deep = kb.state["papers"].get(meta["sha256"], {}).get("deep")
    if deep:
        out.append(f"| 精读 | {note_link(kb, deep, '精读笔记', note).replace('|', chr(92) + '|')} |")
    out += [f"| 原文 | {' · '.join(x.replace('|', chr(92) + '|') for x in links)} |", ""]
    quotes = []
    for key, label in SECTIONS:
        out.append(f"## {label}")
        out.append("")
        if not d[key]:
            out.append(EMPTY.get(key, "原文未说明。"))
        for i, it in enumerate(d[key], 1):
            ref = pdf_link(kb, pdf, it["page"], f"p.{it['page']}", note) if it["page"] else ""
            flag = "" if it["verified"] else " ⚠️ 未核对到原文"
            out.append(f"- {one_line(it['text'])}{'（' + ref + '）' if ref else ''}{flag}")
            if it["evidence"]:
                quotes.append(f"> - **{label} {i}**（p.{it['page'] or '?'}）：{one_line(it['evidence'])}")
        out.append("")
    out += ["> [!quote]- 原文依据（点开核对）", *quotes, "",
            f"*初读由 AI 完成，提取方式：{meta['method']}。引用前请核对原文。*", "", END]
    return "\n".join(out)


def note_name(d):
    a = d["authors"][0]
    if re.search(r"[\u4e00-\u9fff]", a):
        who = re.sub(r"\s", "", a)
    else:
        who = a.split(",")[0].strip() if "," in a else a.split()[-1]
    return safe_name(f"{who}{d['year']} - {d['title']}") + ".md"


def saved(kb, sha, kind="extraction"):
    """The last checked version; the working draft next to it may be half edited."""
    c = kb.cache(sha)
    return read_json(c / f"{kind}.saved.json") or (read_json(c / "extraction.json") if kind == "extraction" else None)


def store_first(kb, sha, d, meta, forced=None):
    pdf, z = Path(meta["pdf"]), meta.get("zotero") or {}
    note = find_note(kb, sha) or free_path(kb.notes / note_name(d))
    kb.state["papers"][sha]["note"] = kb.rel(note)
    vals = {"title": d["title"], "title_zh": d["title_zh"], "authors": d["authors"],
            "year": int(d["year"]) if d["year"] else "", "venue": d["venue"], "doi": d["doi"],
            "paper_type": d["paper_type"], "summary": one_line(d["summary"]), "pdf": kb.rel(pdf),
            "zotero": f"zotero://select/library/items/{z['item_key']}" if z.get("item_key") else "",
            "pdf_sha256": sha, "extracted_with": meta["method"], "first_read": dt.date.today().isoformat()}
    tags = [re.sub(r"\s+", "-", t.lstrip("#")) for t in d["tags"]]
    updated = merge_note(note, vals, render(kb, d, meta, note), d["title"], "我的笔记",
                         {"status": "已初读", "tags": tags}, ("first_read",), forced)
    return note, updated


def cmd_save(a):
    kb = KB(find_kb(a.kb))
    pdf = Path(os.path.abspath(Path(a.pdf).expanduser()))
    if not pdf.is_file():
        raise Stop(f"找不到文件：{pdf}")
    sha = kb.sha(pdf)
    cache = kb.cache(sha)
    meta = read_json(cache / "meta.json")
    if not meta:
        raise Stop("还没有提取这篇论文，请先运行 extract。")
    meta["pdf"] = str(pdf)
    src = Path(a.json_file).expanduser() if a.json_file else cache / "extraction.json"
    d = read_json(src)
    if d is None:
        raise Stop(f"找不到拆解结果：{src}")
    errors, warns = validate(d, load_pages(cache), a.allow_unverified)
    for w in warns:
        say("提醒：" + w)
    if errors:
        for e in errors:
            say("错误：" + e)
        raise Stop(f"{len(errors)} 处需要修改，未写入笔记。改好 {src} 后重新运行 save。", 2)
    if a.check:
        say("检查通过，未写入（--check）。")
        return
    old = kb.state["papers"].get(sha)
    if d["doi"]:
        for s, p in kb.state["papers"].items():
            if s != sha and p.get("doi", "").lower() == d["doi"].lower():
                say(f"提醒：知识库里已有相同 DOI 的论文：{p['note']}（可能是同一篇的不同版本）")
    kb.state["papers"][sha] = {**(old or {}), "pdf": kb.rel(pdf), "title": d["title"], "doi": d["doi"],
                               "saved": dt.datetime.now().isoformat(timespec="seconds")}
    note, updated = store_first(kb, sha, d, meta)
    write_json(cache / "extraction.json", d)
    write_json(cache / "extraction.saved.json", d)
    kb.save_state()
    build_index(kb)
    n = sum(len(d[k]) for k, _ in SECTIONS)
    ok = sum(it["verified"] for k, _ in SECTIONS for it in d[k])
    say(f"已{'更新' if updated else '存入'}知识库：{kb.rel(note)}")
    say(f"共 {n} 条，{ok} 条已核对到原文。")


# ---------------------------------------------------------------- deep reading
def resolve_paper(kb, arg):
    """Accept the PDF or either note of a paper that has been first-read."""
    p = Path(os.path.abspath(Path(arg).expanduser()))
    if not p.is_file():
        raise Stop(f"找不到文件：{p}")
    if p.suffix.lower() == ".md":
        sha = front_value(split_front(p.read_text(encoding="utf-8"))[0], "pdf_sha256")
    else:
        sha = kb.sha(p)
    if sha not in kb.state["papers"]:
        raise Stop("这篇还没有完成初读。先走初读流程，再精读。")
    meta = read_json(kb.cache(sha) / "meta.json")
    if not meta:
        raise Stop("找不到这篇论文的全文缓存，请先对它的 PDF 运行 extract。")
    return sha, meta


DEEP_TEMPLATE = {
    "thesis": [{"text": "", "page": 0, "evidence": ""}],
    "argument": [{"text": "", "page": 0, "evidence": "", "assumption": ""}],
    "variables": [{"name": "", "text": "", "page": 0, "evidence": ""}],
    "equations": [{"latex": "", "text": "", "page": 0, "evidence": ""}],
    "identification": [{"text": "", "page": 0, "evidence": ""}],
    "replication": [{"text": "", "page": 0, "evidence": ""}],
    "figures": [{"label": "", "text": "", "supports": "", "page": 0, "evidence": ""}],
    "critique": [{"text": "", "basis": ""}],
    "use_for_me": [],
    "questions": [],
    "cards": [{"type": "concept", "name": "", "aliases": [], "definition": "", "text": "", "page": 0,
               "evidence": "", "stance": "", "related": []}],
}


def cmd_deep(a):
    kb = KB(find_kb(a.kb))
    sha, meta = resolve_paper(kb, a.paper)
    if meta["method"] in ("mineru-flash", "pdf-text-layer") and not a.allow_quick:
        raise Stop(f"这篇的全文是快速提取的（{meta['method']}），公式和表格不可靠，不适合直接精读。请让用户选择：\n"
                   f"  A. 用高质量解析重新提取（推荐）：extract \"{meta['pdf']}\" --engine local（或经用户同意用 remote），再运行 deep\n"
                   f"  B. 仍用现有全文：加 --allow-quick，涉及公式和表格的内容要对照 PDF", 3)
    cache = kb.cache(sha)
    draft = cache / "deep.json"
    if a.force or not draft.exists():
        old = None if a.force else read_json(cache / "deep.saved.json")
        write_json(draft, old or DEEP_TEMPLATE)
    say(f"精读：{kb.state['papers'][sha]['title']}（{meta['pages']} 页，{meta['method']}）")
    say(f"全文：{cache / 'paper.md'}")
    say(f"初读：{kb.root / kb.state['papers'][sha]['note']}")
    say(f"填写：{draft}")
    cards = collect_cards(kb)
    if cards:
        say("已有卡片（同一个东西要沿用原名）：")
        for t, label in CARD_TYPES.items():
            names = [c["name"] for c in cards.values() if c["type"] == t]
            if names:
                say(f"  {label}（{t}）：{'、'.join(names)}")
    say(f"保存：deep-save \"{meta['pdf']}\"")


def validate_deep(d, pages, allow):
    errors, warns = [], []
    if not isinstance(d, dict):
        return ["顶层必须是一个 JSON 对象"], warns
    flat = {n: squash(t) for n, t in pages.items()}
    raw = numbers("\n".join(pages.values()))
    for key, label, extra in DEEP_SECTIONS:
        d[key] = check_items(d.get(key), key, flat, raw, allow, errors, warns, extra)
        for i, it in enumerate(d[key], 1):
            for k in {"variables": ("name",), "figures": ("label",)}.get(key, ()):
                if not it[k]:
                    errors.append(f"{key}[{i}] 缺少 {k}")
    for key, label in (("thesis", "核心主张"), ("argument", "论证链")):
        if not d[key]:
            errors.append(f"{key}（{label}）至少要有一条")
    out = []
    for i, it in enumerate(d.get("critique") or [], 1):
        it = it if isinstance(it, dict) else {"text": str(it)}
        text, basis = str(it.get("text") or "").strip(), str(it.get("basis") or "").strip()
        if not text and not basis:
            continue
        if not text or not basis:
            errors.append(f"critique[{i}] 要同时写 text（质疑）和 basis（依据论文的哪一处、为什么成立）")
        out.append({"text": text, "basis": basis})
    d["critique"] = out
    for key in ("use_for_me", "questions"):
        v = d.get(key) or []
        if not isinstance(v, list):
            errors.append(f"{key} 必须是数组")
            v = []
        d[key] = [t for t in (str(x.get("text") or "" if isinstance(x, dict) else x).strip() for x in v) if t]
    src = [c for c in (d.get("cards") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()]
    items = check_items([{**c, "text": c.get("text") or ""} for c in src], "cards", flat, raw, allow, errors, warns,
                        ("name", "type", "definition", "stance"))
    if len(items) == len(src):
        seen = set()
        for i, (c, it) in enumerate(zip(src, items), 1):
            if it["type"] not in CARD_TYPES:
                errors.append(f"cards[{i}] 的 type 只能是 {' / '.join(CARD_TYPES)}")
            if not squash(it["name"]):
                errors.append(f"cards[{i}] 的 name 要包含文字")
            if (it["type"], squash(it["name"])) in seen:
                errors.append(f"cards[{i}] 与前面的卡片重名：{it['name']}，请合并")
            seen.add((it["type"], squash(it["name"])))
            for k in ("aliases", "related"):
                v = c.get(k) or []
                it[k] = [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []
    d["cards"] = items
    if not items and not any(e.startswith("cards") for e in errors):
        warns.append("没有写 cards：这篇不会进入知识卡片")
    return errors, warns


def ref(kb, pdf, it, note):
    link = f"（{pdf_link(kb, pdf, it['page'], 'p.%d' % it['page'], note)}）" if it["page"] else ""
    return link + ("" if it["verified"] else " ⚠️ 未核对到原文")


def render_deep(kb, sha, d, meta, note):
    pdf, first = Path(meta["pdf"]), kb.state["papers"][sha]["note"]
    out = [BEGIN, "", f"{note_link(kb, first, '初读笔记', note)} · {pdf_link(kb, pdf, 0, 'PDF', note)}", ""]
    quotes = []
    for key, label, _ in DEEP_SECTIONS:
        out += [f"## {label}", ""]
        if not d[key]:
            out.append("原文未说明，或不适用于这类论文。")
        for i, it in enumerate(d[key], 1):
            r = ref(kb, pdf, it, note)
            lead = f"**{one_line(it.get('name') or it.get('label') or '')}**：" if it.get("name") or it.get("label") else ""
            num = f"{i}." if key == "argument" else "-"
            out.append(f"{num} {lead}{one_line(it['text'])}{r}")
            if it.get("latex"):
                tex = it["latex"].strip().strip("$").strip()
                out += ["", "$$", tex, "$$", ""]
            if it.get("supports"):
                out.append(f"    - 支持的结论：{one_line(it['supports'])}")
            if it.get("assumption"):
                out.append(f"    - 隐含假设（AI 判断）：{one_line(it['assumption'])}")
            if it["evidence"]:
                quotes.append(f"> - **{label} {i}**（p.{it['page'] or '?'}）：{one_line(it['evidence'])}")
        out.append("")
    out += ["## 质疑与批判（AI 判断）", "", "> 这一部分是 AI 的看法，不是作者的说法，需要你判断是否成立。", ""]
    for c in d["critique"]:
        out += [f"- {one_line(c['text'])}", f"    - 理由：{one_line(c['basis'])}"]
    if not d["critique"]:
        out.append("没有写。")
    out += ["", "## 对我的研究有什么用（AI 建议）", ""] + ([f"- {one_line(x)}" for x in d["use_for_me"]] or ["没有写。"])
    out += ["", "## 留给我思考的问题", ""] + ([f"{i}. {one_line(x)}" for i, x in enumerate(d["questions"], 1)] or ["没有写。"])
    paths = kb.state.get("cards", {})
    links = []
    for k, c in collect_cards(kb).items():
        if any(e["sha"] == sha for e in c["entries"]) and k in paths:
            links.append(note_link(kb, paths[k], f"{CARD_TYPES[c['type']]}：{c['name']}", note))
    out += ["", "## 知识卡片", "", " · ".join(links) if links else "没有。", "",
            "> [!quote]- 原文依据（点开核对）", *quotes, "",
            f"*精读由 AI 完成，提取方式：{meta['method']}。带页码的内容已核对原文依据是否存在，概括是否准确仍需你判断。*", "", END]
    return "\n".join(out)


def cmd_deep_save(a):
    kb = KB(find_kb(a.kb))
    sha, meta = resolve_paper(kb, a.paper)
    cache = kb.cache(sha)
    src = Path(a.json_file).expanduser() if a.json_file else cache / "deep.json"
    d = read_json(src)
    if d is None:
        raise Stop("还没有精读草稿，请先运行 deep。")
    errors, warns = validate_deep(d, load_pages(cache), a.allow_unverified)
    for w in warns:
        say("提醒：" + w)
    if errors:
        for e in errors:
            say("错误：" + e)
        raise Stop(f"{len(errors)} 处需要修改，未写入笔记。改好 {src} 后重新运行 deep-save。", 2)
    if a.check:
        say("检查通过，未写入（--check）。")
        return
    p = kb.state["papers"][sha]
    first = find_note(kb, sha)
    if not first:
        raise Stop("找不到这篇的初读笔记，请先重新运行 save。")
    p["note"] = kb.rel(first)
    note = find_note(kb, sha, deep=True) or free_path(kb.deep_notes / (safe_name("精读 " + first.stem) + ".md"))
    before = read_json(cache / "deep.saved.json")
    write_json(cache / "deep.saved.json", d)
    old_deep = dict(p)
    p["deep"] = kb.rel(note)
    p.setdefault("deep_saved", dt.datetime.now().isoformat(timespec="seconds"))
    try:
        plan_cards(kb)
        vals = {"title": p["title"], "kind": "精读", "pdf_sha256": sha, "extracted_with": meta["method"],
                "deep_read": dt.date.today().isoformat()}
        updated = merge_note(note, vals, render_deep(kb, sha, d, meta, note), "精读：" + p["title"], "我的思考", sticky=("deep_read",))
    except Stop:
        # Nothing was written: put the saved version back so cards keep matching the note.
        kb.state["papers"][sha] = old_deep
        if before is None:
            (cache / "deep.saved.json").unlink()
        else:
            write_json(cache / "deep.saved.json", before)
        raise
    write_json(cache / "deep.json", d)
    kb.save_state()
    status = front_value(split_front(first.read_text(encoding="utf-8"))[0], "status")
    try:
        store_first(kb, sha, saved(kb, sha), meta, {"status": "已精读"} if status in ("", "已初读", "待精读") else None)
    except Stop as e:
        say(f"提醒：初读笔记没有更新。{e}")
    changed = write_cards(kb)
    kb.save_state()
    build_index(kb)
    items = [it for k, _, _ in DEEP_SECTIONS for it in d[k]] + d["cards"]
    say(f"已{'更新' if updated else '存入'}精读笔记：{kb.rel(note)}")
    say(f"共 {len(items)} 条，{sum(i['verified'] for i in items)} 条已核对到原文；AI 判断 {len(d['critique'])} 条。")
    say(f"涉及卡片 {len(d['cards'])} 张。")
    todo = [c for k, c in changed.items() if any(e["sha"] == sha for e in c["entries"]) and needs_synth(kb, k, c)]
    if todo:
        say("这些卡片已有两篇以上论文，可以做跨论文归纳：" + "、".join(c["name"] for c in todo))


# ---------------------------------------------------------------- knowledge cards
def collect_cards(kb):
    """Group the cards of all deep-read papers. Same type + same name or alias = same card."""
    cards, names = {}, {}
    order = sorted((p.get("deep_saved", ""), sha) for sha, p in kb.state["papers"].items() if p.get("deep"))
    for _, sha in order:
        d = read_json(kb.cache(sha) / "deep.saved.json") or {}
        for c in d.get("cards", []):
            mine = [(c["type"], squash(n)) for n in [c["name"], *c["aliases"]] if squash(n)]
            key = next((names[m] for m in mine if m in names), None)
            if key is None:
                key = f"{c['type']}:{squash(c['name'])}"
                cards[key] = {"type": c["type"], "name": c["name"], "aliases": [], "definition": "", "entries": [], "related": []}
            card = cards[key]
            for m in mine:
                names.setdefault(m, key)
            for n in [c["name"], *c["aliases"]]:
                if n != card["name"] and n not in card["aliases"]:
                    card["aliases"].append(n)
            card["definition"] = card["definition"] or c["definition"]
            card["related"] += [x for x in c["related"] if x not in card["related"]]
            card["entries"].append({"sha": sha, **c})
    return cards


def find_card(kb, cards, name):
    q = squash(name)
    hits = [k for k, c in cards.items() if q and q in [squash(n) for n in [c["name"], *c["aliases"]]]]
    if not hits:
        raise Stop(f"没有叫“{name}”的卡片。运行 cards 查看全部。")
    if len(hits) > 1:
        raise Stop("有多张同名卡片，请加上类型，例如 --type " + " / ".join(k.split(":")[0] for k in hits))
    return hits[0]


def synth_path(kb, key):
    return kb.dir / "synth" / (hashlib.sha256(key.encode()).hexdigest()[:16] + ".json")


def needs_synth(kb, key, card):
    shas = {e["sha"] for e in card["entries"]}
    s = read_json(synth_path(kb, key)) or {}
    return len(shas) >= 2 and (not s.get("points") or set(s.get("based_on", [])) != shas)


def plan_cards(kb):
    """Give every card a stable file; follow cards the user moved or renamed."""
    paths = kb.state.setdefault("cards", {})
    used = {v.casefold() for v in paths.values()}
    for key, c in collect_cards(kb).items():
        cur = paths.get(key)
        if cur and (kb.root / cur).exists():
            continue
        moved = find_marked(kb.cards, "card_id", key)
        if moved:
            paths[key] = kb.rel(moved)
        elif not cur:
            path = free_path(kb.cards / CARD_TYPES[c["type"]] / (safe_name(c["name"], 120) + ".md"))
            base, i = path, 2
            while kb.rel(path).casefold() in used:
                path = base.with_name(f"{base.stem} ({i}).md")
                i += 1
            paths[key] = kb.rel(path)
        used.add(paths[key].casefold())
    return paths


def write_cards(kb):
    paths, cards = plan_cards(kb), collect_cards(kb)
    by_name = {}
    for k, c in cards.items():
        for n in [c["name"], *c["aliases"]]:
            by_name.setdefault(squash(n), k)
    for key, rel in list(paths.items()):
        c, note = cards.get(key), kb.root / rel
        if c is None:
            if note.exists():
                front, _ = split_front(note.read_text(encoding="utf-8"))
                vals = {"card_id": key, "type": front_value(front, "type"), "papers": 0}
                try:
                    merge_note(note, vals, "\n".join([BEGIN, "", "目前没有论文用到这张卡片。", "", END]), note.stem, "我的理解")
                except Stop as e:
                    say("提醒：" + str(e))
            continue
        out = [BEGIN, ""]
        if c["definition"]:
            out += ["> [!abstract] 含义（AI 概括）", f"> {one_line(c['definition'])}", ""]
        out += ["## 各论文怎么说", ""]
        for e in sorted(c["entries"], key=lambda e: str((saved(kb, e["sha"]) or {}).get("year") or "")):
            p, meta = kb.state["papers"][e["sha"]], read_json(kb.cache(e["sha"]) / "meta.json")
            stance = f"【{one_line(e['stance'])}】" if e["stance"] else ""
            out += [f"### {note_link(kb, p['deep'], Path(p['note']).stem, note)}", "",
                    f"{stance}{one_line(e['text'])}{ref(kb, Path(meta['pdf']), e, note)}", ""]
            if e["evidence"]:
                out += [f"> 原文：{one_line(e['evidence'])}", ""]
        shas = {e["sha"] for e in c["entries"]}
        syn = read_json(synth_path(kb, key)) or {}
        points = [x for x in syn.get("points", []) if set(x["papers"]) <= shas]
        if points:
            out += ["## 跨论文归纳（AI 判断）", ""]
            if set(syn["based_on"]) != shas:
                out += ["> 归纳之后论文有变动，这部分需要更新。", ""]
            for x in points:
                who = "、".join(note_link(kb, kb.state["papers"][h]["deep"], Path(kb.state["papers"][h]["note"]).stem.split(" - ")[0], note) for h in x["papers"])
                out.append(f"- **{x['kind']}**：{one_line(x['text'])}（{who}）")
            out.append("")
        rel_keys = [by_name.get(squash(n)) for n in c["related"]]
        links = [note_link(kb, paths[k], cards[k]["name"], note) if k and k != key else one_line(n)
                 for n, k in zip(c["related"], rel_keys) if k != key]
        if links:
            out += ["## 相关", "", " · ".join(links), ""]
        out.append(END)
        vals = {"card_id": key, "type": CARD_TYPES[c["type"]], "aliases": c["aliases"], "papers": len(shas)}
        try:
            merge_note(note, vals, "\n".join(out), c["name"], "我的理解")
        except Stop as e:
            say("提醒：" + str(e))
    write_map(kb, cards, paths)
    return cards


def write_map(kb, cards, paths):
    md = kb.root / "知识地图.md"
    if md.exists() and INDEX_MARK not in md.read_text(encoding="utf-8", errors="replace"):
        say("提醒：知识地图.md 不是本工具生成的，未改动。")
        return
    n = sum(1 for p in kb.state["papers"].values() if p.get("deep"))
    out = [INDEX_MARK, "", "# 知识地图", "", f"来自 {n} 篇精读论文，共 {len(cards)} 张卡片。", ""]
    for t, label in CARD_TYPES.items():
        group = sorted(((len({e["sha"] for e in c["entries"]}), c["name"], k) for k, c in cards.items() if c["type"] == t), key=lambda x: (-x[0], x[1]))
        if not group:
            continue
        out += [f"## {label}", "", "| 卡片 | 论文数 | 跨论文归纳 |", "|---|---|---|"]
        for m, name, k in group:
            state = "—" if m < 2 else ("待归纳" if needs_synth(kb, k, cards[k]) else "已归纳")
            link = note_link(kb, paths[k], cell(name), md).replace("|", "\\|", 1)
            out.append(f"| {link} | {m} | {state} |")
        out.append("")
    write_text(md, "\n".join(out))


def cmd_cards(a):
    kb = KB(find_kb(a.kb))
    cards = {k: c for k, c in collect_cards(kb).items() if not a.type or c["type"] == a.type}
    if not a.name:
        say(f"共 {len(cards)} 张卡片。")
        for k, c in sorted(cards.items(), key=lambda x: (x[1]["type"], -len(x[1]["entries"]))):
            flag = "  ← 待归纳" if needs_synth(kb, k, c) else ""
            say(f"  [{CARD_TYPES[c['type']]}] {c['name']}：{len(c['entries'])} 篇{flag}")
        return
    key = find_card(kb, cards, a.name)
    c = cards[key]
    say(f"[{CARD_TYPES[c['type']]}] {c['name']}")
    for e in c["entries"]:
        p = kb.state["papers"][e["sha"]]
        say(f"- {e['sha'][:8]}  {Path(p['note']).stem}\n    {e['stance'] + '：' if e['stance'] else ''}{one_line(e['text'])}（p.{e['page']}）\n    精读笔记：{kb.root / p['deep']}")
    draft = synth_path(kb, key).with_suffix(".draft.json")
    if not draft.exists():
        write_json(draft, {"points": [{"kind": "一致", "text": "", "papers": []}]})
    say(f"归纳草稿：{draft}\n保存：synth \"{c['name']}\" --type {c['type']}")


def cmd_synth(a):
    kb = KB(find_kb(a.kb))
    cards = {k: c for k, c in collect_cards(kb).items() if not a.type or c["type"] == a.type}
    key = find_card(kb, cards, a.name)
    shas = sorted({e["sha"] for e in cards[key]["entries"]})
    if len(shas) < 2:
        raise Stop("这张卡片只有一篇论文，还不能做跨论文归纳。")
    d = read_json(synth_path(kb, key).with_suffix(".draft.json"))
    if d is None:
        raise Stop("还没有归纳草稿，请先运行 cards \"<卡片名>\"。")
    errors, points = [], []
    for i, x in enumerate((d.get("points") if isinstance(d, dict) else None) or [], 1):
        ids = [str(v) for v in x.get("papers") or []]
        full = [next((s for s in shas if len(v) >= 8 and s.startswith(v)), None) for v in ids]
        if x.get("kind") not in SYNTH_KINDS:
            errors.append(f"points[{i}] 的 kind 只能是 {' / '.join(SYNTH_KINDS)}")
        if not str(x.get("text") or "").strip():
            errors.append(f"points[{i}] 缺少 text")
        if None in full:
            errors.append(f"points[{i}] 的 papers 里有不属于这张卡片的编号：{', '.join(v for v, f in zip(ids, full) if not f)}")
        elif len(set(full)) < (1 if x.get("kind") == "空白" else 2):
            errors.append(f"points[{i}] 至少要引用两篇论文（“空白”至少一篇）")
        points.append({"kind": x.get("kind"), "text": str(x.get("text") or "").strip(), "papers": sorted({f for f in full if f})})
    if not points:
        errors.append("points 不能为空")
    if errors:
        for e in errors:
            say("错误：" + e)
        raise Stop(f"{len(errors)} 处需要修改，未写入。", 2)
    write_json(synth_path(kb, key), {"card": key, "points": points, "based_on": shas})
    write_cards(kb)
    kb.save_state()
    say(f"已更新卡片：{kb.state['cards'][key]}")


# ---------------------------------------------------------------- index
def build_index(kb):
    rows = []
    for sha, p in kb.state["papers"].items():
        d = saved(kb, sha)
        if d and p.get("note") and (kb.root / p["note"]).exists():
            rows.append((d, p))
    rows.sort(key=lambda r: (-(int(r[0]["year"] or 0)), r[0]["title"]))
    md = kb.root / "论文总览.md"
    if md.exists() and INDEX_MARK not in md.read_text(encoding="utf-8", errors="replace"):
        say("提醒：论文总览.md 不是本工具生成的，未改动。")
    else:
        out = [INDEX_MARK, "", "# 论文总览", "", f"共 {len(rows)} 篇，按年份排序。", "",
               "| 论文 | 年份 | 期刊/会议 | 一句话概括 | 精读 |", "|---|---|---|---|---|"]
        for d, p in rows:
            link = note_link(kb, p["note"], cell(Path(p["note"]).stem), md).replace("|", "\\|", 1)
            deep = note_link(kb, p["deep"], "精读", md).replace("|", "\\|", 1) if p.get("deep") else "—"
            out.append(f"| {link} | {cell(d['year'])} | {cell(d['venue'])} | {cell(d['summary'])} | {deep} |")
        write_text(md, "\n".join(out) + "\n")
    tmp = kb.dir / "matrix.csv.tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["题目", "作者", "年份", "期刊/会议", "DOI", "一句话概括", *[l for _, l in SECTIONS], "笔记"])
        for d, p in rows:
            def safe(v):  # keep spreadsheets from running text as a formula
                return "'" + v if v[:1] in "=+-@" and v[:1] else v
            w.writerow([safe(x) for x in [d["title"], "；".join(d["authors"]), d["year"], d["venue"], d["doi"], d["summary"],
                        *["\n".join(f"{i}. {one_line(it['text'])}（p.{it['page']}）" for i, it in enumerate(d[k], 1)) for k, _ in SECTIONS], p["note"]]])
    os.replace(tmp, kb.root / "文献矩阵.csv")
    return len(rows)


def cmd_index(a):
    kb = KB(find_kb(a.kb))
    if kb.state.get("cards"):
        write_cards(kb)
        kb.save_state()
    say(f"已更新总览、文献矩阵和知识卡片（{build_index(kb)} 篇）。")


# ---------------------------------------------------------------- cli
def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="paper_kb.py", description="论文初读拆解并存入个人知识库")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help):
        s = sub.add_parser(name, help=help)
        s.set_defaults(fn=fn)
        s.add_argument("--kb", help="知识库文件夹；省略时自动查找", required=(name == "init"))
        return s

    s = add("init", cmd_init, "初始化或修改知识库设置")
    s.add_argument("--pdf-dir", action="append", help="论文 PDF 文件夹，可重复")
    s.add_argument("--notes-dir")
    s.add_argument("--zotero", help="Zotero 数据文件夹（只读，用于题录和跳转链接）")
    s.add_argument("--engine", choices=["local", "remote", "flash", "text"])
    s.add_argument("--links", choices=["wikilink", "markdown"], help="Obsidian 用 wikilink，其他软件用 markdown")
    s.add_argument("--no-default", action="store_true", help="不设为默认知识库")
    add("doctor", cmd_doctor, "检查环境")
    s = add("pending", cmd_pending, "列出还没拆解的论文")
    s.add_argument("--deep", action="store_true", help="列出标为“待精读”的论文")
    s.add_argument("--json", action="store_true")
    s.add_argument("--limit", type=int, default=20)
    s = add("extract", cmd_extract, "提取一篇 PDF 的全文")
    s.add_argument("pdf")
    s.add_argument("--engine", choices=["local", "remote", "flash", "text"])
    s.add_argument("--copy-in", action="store_true", help="先把 PDF 复制进知识库")
    s.add_argument("--wait", type=int, default=90, help="最多等待的秒数")
    s.add_argument("--force", action="store_true", help="重新提取并清空拆解模板")
    s = add("save", cmd_save, "核对拆解结果并写入笔记")
    s.add_argument("pdf")
    s.add_argument("--json-file", help="默认使用 extract 生成的 extraction.json")
    s.add_argument("--check", action="store_true", help="只检查，不写入")
    s.add_argument("--allow-unverified", action="store_true", help="允许保存核对不到原文的条目（会标 ⚠️）")
    s = add("deep", cmd_deep, "准备精读一篇已初读的论文")
    s.add_argument("paper", help="PDF 或它的笔记")
    s.add_argument("--allow-quick", action="store_true", help="全文是快速提取的也继续（需用户同意）")
    s.add_argument("--force", action="store_true", help="清空草稿重新开始（已保存的笔记不受影响）")
    s = add("deep-save", cmd_deep_save, "核对精读结果，写入精读笔记和知识卡片")
    s.add_argument("paper", help="PDF 或它的笔记")
    s.add_argument("--json-file", help="默认使用 deep 生成的 deep.json")
    s.add_argument("--check", action="store_true", help="只检查，不写入")
    s.add_argument("--allow-unverified", action="store_true", help="允许保存核对不到原文的条目（会标 ⚠️）")
    s = add("cards", cmd_cards, "列出知识卡片；给出名称时显示各论文内容并准备归纳")
    s.add_argument("name", nargs="?")
    s.add_argument("--type", choices=list(CARD_TYPES))
    s = add("synth", cmd_synth, "保存一张卡片的跨论文归纳")
    s.add_argument("name")
    s.add_argument("--type", choices=list(CARD_TYPES))
    add("index", cmd_index, "重建总览、文献矩阵和知识卡片")
    a = p.parse_args(argv)
    try:
        a.fn(a)
        return 0
    except Stop as e:
        say(str(e))
        return e.code


if __name__ == "__main__":
    sys.exit(main())
