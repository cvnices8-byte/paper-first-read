#!/usr/bin/env python3
"""paper-first-read: turn paper PDFs into checked first-read notes.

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

VERSION = "0.1.1"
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
- `{notes}` 里每篇笔记的“我的笔记”部分属于用户，不要改动。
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
        ("AGENTS.md", AGENTS_MD.format(notes=cfg["notes_dir"])),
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


def mineru_version():
    exe = shutil.which("mineru")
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
        r = subprocess.run(["mineru", "server", "status", "--json"], capture_output=True, text=True, encoding="utf-8")
        try:
            d = json.loads(r.stdout)
            tiers = d.get("parse_server", {}).get("local", {}).get("supported_tiers") or []
            say(f"  后台服务：{'运行中' if d.get('running') else '未运行（提取时会自动启动）'}")
            say(f"  本地可用档位：{'、'.join(tiers) if tiers else '尚未配置（见 references/mineru.md）'}")
        except ValueError:
            say("  后台服务：未运行（提取时会自动启动）")
    say(f"文本层备用工具 pdftotext：{'有' if shutil.which('pdftotext') else '无'}")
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


def cmd_pending(a):
    kb = KB(find_kb(a.kb))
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
    r = subprocess.run(["mineru", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise Stop("MinerU 没有返回可读取的结果：" + (r.stderr or r.stdout or "无输出").strip()[-400:])


def mineru_extract(pdf, engine, wait):
    if not shutil.which("mineru"):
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
            subprocess.run(["mineru", "server", "start"], capture_output=True)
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
    if not shutil.which("pdftotext"):
        raise Stop("没有 pdftotext，无法提取文本层。请改用 MinerU。\n" + CHOICES, 3)
    r = subprocess.run(["pdftotext", "-enc", "UTF-8", str(pdf), "-"], capture_output=True)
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
        items = d.get(key)
        if items is None:
            items = []
        if not isinstance(items, list):
            errors.append(f"{key} 必须是数组")
            d[key] = []
            continue
        kept = []
        for i, it in enumerate(items, 1):
            where = f"{key}[{i}]"
            if not isinstance(it, dict):
                errors.append(f"{where} 必须是 {{text, page, evidence}}")
                continue
            text, ev = str(it.get("text") or "").strip(), str(it.get("evidence") or "").strip()
            if not text and not ev:
                continue
            if not text:
                errors.append(f"{where} 缺少 text")
                continue
            try:
                page = int(it.get("page") or 0)
            except (TypeError, ValueError):
                page = 0
            item = {"text": text, "page": page, "evidence": ev, "verified": False}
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
        d[key] = kept
    for key, label in SECTIONS[:1] + SECTIONS[4:5]:
        if not d.get(key):
            errors.append(f"{key}（{label}）至少要有一条")
    return errors, warns


# ---------------------------------------------------------------- note rendering
MANAGED = ["title", "title_zh", "authors", "year", "venue", "doi", "paper_type", "summary",
           "pdf", "zotero", "pdf_sha256", "extracted_with", "first_read"]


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
    out = [BEGIN, "", f"> [!summary] 一句话概括", f"> {one_line(d['summary'])}", "",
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
    s = f"{who}{d['year']} - {d['title']}"
    s = re.sub(r"[\\/:*?\"<>|#^\[\]\x00-\x1f]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    while len(s.encode("utf-8")) > 180:
        s = s[:-1]
    return s.strip(" .") + ".md"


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
    note = kb.root / old["note"] if old and (kb.root / old["note"]).exists() else kb.notes / note_name(d)
    if old is None or not note.exists():
        base, i = note, 2
        while note.exists() and sha not in note.read_text(encoding="utf-8", errors="replace"):
            note = base.with_name(f"{base.stem} ({i}).md")
            i += 1
    front, body = {}, None
    if note.exists():
        front, body = split_front(note.read_text(encoding="utf-8"))
        if body.count(BEGIN) != 1 or body.count(END) != 1 or body.index(BEGIN) > body.index(END):
            raise Stop(f"{note} 里的自动生成标记被改动过，为避免覆盖你的内容，没有写入。")
    z = meta.get("zotero") or {}
    vals = {"title": d["title"], "title_zh": d["title_zh"], "authors": d["authors"],
            "year": int(d["year"]) if d["year"] else "", "venue": d["venue"], "doi": d["doi"],
            "paper_type": d["paper_type"], "summary": one_line(d["summary"]), "pdf": kb.rel(pdf),
            "zotero": f"zotero://select/library/items/{z['item_key']}" if z.get("item_key") else "",
            "pdf_sha256": sha, "extracted_with": meta["method"], "first_read": dt.date.today().isoformat()}
    lines = [f"{k}: {yaml_value(vals[k])}" for k in MANAGED if vals[k] != ""]
    if "first_read" in front:
        lines[-1] = front["first_read"]
    # Everything the user added or changed outside the managed keys is kept as is.
    keep = {k: v for k, v in front.items() if k not in MANAGED}
    keep.setdefault("status", 'status: "已初读"')
    tags = [re.sub(r"\s+", "-", t.lstrip("#")) for t in d["tags"]]
    keep.setdefault("tags", "tags: " + yaml_value(tags))
    head = "---\n" + "\n".join(lines + list(keep.values())) + "\n---\n"
    auto = render(kb, d, meta, note)
    if body is None:
        text = f"{head}\n# {one_line(d['title'])}\n\n{auto}\n\n## 我的笔记\n\n"
    else:
        s, e = body.index(BEGIN), body.index(END) + len(END)
        text = head + body[:s] + auto + body[e:]
    write_text(note, text)
    write_json(cache / "extraction.json", d)
    kb.state["papers"][sha] = {"note": kb.rel(note), "pdf": kb.rel(pdf), "title": d["title"], "doi": d["doi"], "saved": dt.datetime.now().isoformat(timespec="seconds")}
    kb.save_state()
    build_index(kb)
    n = sum(len(d[k]) for k, _ in SECTIONS)
    ok = sum(it["verified"] for k, _ in SECTIONS for it in d[k])
    say(f"已{'更新' if body is not None else '存入'}知识库：{kb.rel(note)}")
    say(f"共 {n} 条，{ok} 条已核对到原文。")


# ---------------------------------------------------------------- index
def build_index(kb):
    rows = []
    for sha, p in kb.state["papers"].items():
        d = read_json(kb.cache(sha) / "extraction.json")
        if d and (kb.root / p["note"]).exists():
            rows.append((d, p))
    rows.sort(key=lambda r: (-(int(r[0]["year"] or 0)), r[0]["title"]))
    md = kb.root / "论文总览.md"
    if md.exists() and INDEX_MARK not in md.read_text(encoding="utf-8", errors="replace"):
        say("提醒：论文总览.md 不是本工具生成的，未改动。")
    else:
        out = [INDEX_MARK, "", "# 论文总览", "", f"共 {len(rows)} 篇，按年份排序。", "",
               "| 论文 | 年份 | 期刊/会议 | 一句话概括 |", "|---|---|---|---|"]
        for d, p in rows:
            stem = Path(p["note"]).stem
            if kb.config.get("links") == "markdown":
                from urllib.parse import quote
                link = f"[{cell(stem)}]({quote(p['note'])})"
            else:
                link = f"[[{p['note'][:-3]}\\|{cell(stem)}]]"
            out.append(f"| {link} | {cell(d['year'])} | {cell(d['venue'])} | {cell(d['summary'])} |")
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
    say(f"已更新 论文总览.md 和 文献矩阵.csv（{build_index(kb)} 篇）。")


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
    add("index", cmd_index, "重建总览和文献矩阵")
    a = p.parse_args(argv)
    try:
        a.fn(a)
        return 0
    except Stop as e:
        say(str(e))
        return e.code


if __name__ == "__main__":
    sys.exit(main())
