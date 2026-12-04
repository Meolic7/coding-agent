"""Local notebook documents, page previews and passage retrieval."""

import base64
import hashlib
import io
import json
import re
import sqlite3
import threading
import zipfile
from contextlib import closing, contextmanager
from dataclasses import asdict
from itertools import count
from pathlib import Path
from xml.etree import ElementTree as ET

import pypdfium2 as pdfium
import study_chunks
import study_embeddings as embeddings

MAX_FILE = 32 * 1024 * 1024
PDF_LOCK = threading.Lock()
RESEARCH = {
    "单篇精读": "按研究问题、方法、证据与局限精读所选文献。解释术语，列出待核实的问题。",
    "跨论文比较": (
        "逐篇整理问题、方法、数据集、指标和局限，生成 Markdown 对比表。"
        "逐项标注片段引用。未报告的项目注明缺失，评估实验条件是否可比。"
    ),
    "实验规划": (
        "根据文献和用户的问题整理实验计划，区分已有证据、研究假设和未验证预测。"
        "列出对照、变量、评价指标、判定标准和待验证事项。"
    ),
}
MODES = {
    "互动家教": (
        "每次只讲一个概念，先举例建立直觉，再解释原理。"
        "最后提一个检查理解的问题，按学生的回答调整下一步。"
    ),
    "系统讲义": (
        "写出学习目标、先修知识、分节解释、例子和小结。按学生要求改用比较表、报告或提纲。"
    ),
    "练习测验": (
        "按材料出一道题，等学生尝试后再给反馈或提示。根据表现调整难度，学生要求时给出解答。"
    ),
}


def tokens(text):
    parts = []
    for word in re.findall(r"[\u3400-\u9fff]+|[^\W_]+", text.casefold()):
        # Handle mixed Chinese/Latin terms without a language-specific model download.
        for token in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", word):
            if "\u3400" <= token[0] <= "\u9fff":
                parts.extend(token[i : i + 2] for i in range(max(1, len(token) - 1)))
            else:
                parts.append(token)
    return parts


def office_text(kind, data):
    """Read text and explicit outline levels without changing paragraph order."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = (
            ["word/document.xml"]
            if kind == "docx"
            else sorted(
                (n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda n: int(re.search(r"(\d+)\.xml", n)[1]),
            )
        )
        styles_file = "word/styles.xml"
        has_styles = kind == "docx" and styles_file in archive.namelist()
        parts = names + ([styles_file] if has_styles else [])
        if sum(archive.getinfo(n).file_size for n in parts) > MAX_FILE:
            raise ValueError("解压后的文档太大。")
        styles = {}
        if has_styles:
            for style in ET.fromstring(archive.read(styles_file)).findall("{*}style"):
                sid = attribute(style, "styleId")
                styles[sid] = outline_level(
                    style.find("{*}pPr/{*}outlineLvl"), attribute(style.find("{*}name"), "val")
                )
        texts, headings = [], {}
        for n, name in enumerate(names, 1):
            root = ET.fromstring(archive.read(name))
            slide_titles = set()
            for shape in root.findall(".//{*}sp"):
                ph = shape.find("{*}nvSpPr/{*}nvPr/{*}ph")
                if ph is not None and ph.get("type") in {"title", "ctrTitle"}:
                    slide_titles.update(shape.findall(".//{*}p"))
            lines = []
            pos = 0
            for para in root.findall(".//{*}p"):
                line = "".join(t.text or "" for t in para.findall(".//{*}t"))
                style = attribute(para.find("{*}pPr/{*}pStyle"), "val")
                level = (
                    1
                    if para in slide_titles
                    else outline_level(para.find("{*}pPr/{*}outlineLvl"), style)
                    or styles.get(style)
                )
                if level and line.strip():
                    headings.setdefault(n, {})[pos] = (level, line.strip()[:200])
                lines.append(line)
                pos += len(line) + 1
            texts.append("\n".join(lines))
        return texts, headings


def attribute(element, name):
    if element is not None:
        return next((v for k, v in element.attrib.items() if k.split("}")[-1] == name), "")
    return ""


def outline_level(outline, style):
    level = attribute(outline, "val")
    if level in tuple("012345678"):
        return int(level) + 1
    match = re.fullmatch(r"(?:heading|标题)\s*([1-9])", style, re.I)
    return int(match[1]) if match else None


def map_docx_headings(pages, headings):
    mapped = {}
    pos = 0
    entries = iter(sorted(headings.get(1, {}).items()))
    item = next(entries, None)
    for page, text in enumerate(pages, 1):
        while item and item[0] < pos + len(text):
            mapped.setdefault(page, {})[item[0] - pos] = item[1]
            item = next(entries, None)
        pos += len(text)
    return mapped


def document_parts(kind, data, chunking):
    if kind == "pdf":
        with PDF_LOCK, pdfium.PdfDocument(data) as doc:
            if len(doc) > 1200:
                raise ValueError("单份 PDF 最多支持 1200 页。")
            pages = []
            for page in doc:
                with closing(page), closing(page.get_textpage()) as text:
                    pages.append(text.get_text_bounded().replace("\r\n", "\n"))
        return pages, {}
    hints = {}
    if kind in {"docx", "pptx"}:
        parts, hints = office_text(kind, data)
        if kind == "pptx":
            return parts, hints
        text = parts[0]
    elif kind in {"txt", "md", "csv", "chat"}:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
    else:
        raise ValueError("支持 PDF、DOCX、PPTX、TXT、Markdown 和 CSV。")
    pages = (
        list(study_chunks.logical_pages(text))
        if chunking == "structure"
        else [text[i : i + 6000] for i in range(0, len(text), 6000)]
    )
    return pages, map_docx_headings(pages, hints) if hints else {}


def document_pages(kind, data):
    return document_parts(kind, data, "structure")[0]


def reference(row):
    ref = dict(row)
    metadata = ref.pop("metadata", None)
    if metadata:
        ref.update(json.loads(metadata))
    return ref


class Library:
    def __init__(self, path, retrieval="auto", *, chunking="structure"):
        if chunking not in {"structure", "fixed"}:
            raise ValueError("未知切分方式。")
        self.chunking = chunking
        if retrieval == "auto":
            retrieval = "hybrid" if embeddings.model_installed() else "bm25"
        if retrieval not in {"bm25", "hybrid"}:
            raise ValueError("未知检索方式。")
        if retrieval == "hybrid" and not embeddings.model_installed():
            raise ValueError("请先运行 scripts/install_study_model.py 安装本地多语检索模型。")
        self.retrieval = retrieval
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, title TEXT, mode TEXT);
            CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY,
                book INTEGER REFERENCES books,
                title TEXT, kind TEXT, origin TEXT, digest TEXT, data BLOB, pages INTEGER,
                searchable INTEGER, UNIQUE(book,digest));
            CREATE TABLE IF NOT EXISTS pages(source INTEGER REFERENCES sources, number INTEGER,
                text TEXT, PRIMARY KEY(source,number));
            CREATE TABLE IF NOT EXISTS reading_notes(source INTEGER, number INTEGER, note TEXT,
                PRIMARY KEY(source,number), FOREIGN KEY(source,number) REFERENCES pages);
            CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(words, book UNINDEXED,
                source UNINDEXED, page UNINDEXED, excerpt UNINDEXED);
            CREATE TABLE IF NOT EXISTS passage_details(passage INTEGER PRIMARY KEY, metadata TEXT);
            CREATE TABLE IF NOT EXISTS study_vectors(encoder TEXT NOT NULL,
                passage INTEGER NOT NULL, vector BLOB NOT NULL,
                PRIMARY KEY(encoder,passage)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY,
                book INTEGER REFERENCES books,
                question TEXT, answer TEXT, mode TEXT, refs TEXT);
            """)

            db.execute("BEGIN IMMEDIATE")
            if "chunking" not in {r["name"] for r in db.execute("PRAGMA table_info(books)")}:
                db.execute("ALTER TABLE books ADD COLUMN chunking TEXT NOT NULL DEFAULT 'fixed'")

    @staticmethod
    def _book_chunking(db, book):
        row = db.execute("SELECT chunking FROM books WHERE id=?", (book,)).fetchone()
        if not row:
            raise ValueError("找不到这本笔记本。")
        return row[0]

    def set_chunking(self, book, strategy):
        if strategy not in {"structure", "fixed"}:
            raise ValueError("未知切分方式。")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._book_chunking(db, book) == strategy:
                return
            # Rebuild only this notebook. Old vectors must never identify a new passage.
            rowids = count(
                db.execute("SELECT coalesce(max(rowid),0)+1 FROM passages").fetchone()[0]
            )
            old_ids = "SELECT rowid FROM passages WHERE book=?"
            db.execute(f"DELETE FROM study_vectors WHERE passage IN ({old_ids})", (book,))
            db.execute(f"DELETE FROM passage_details WHERE passage IN ({old_ids})", (book,))
            db.execute("DELETE FROM passages WHERE book=?", (book,))
            for src in db.execute(
                "SELECT id,title,kind FROM sources WHERE book=? ORDER BY id", (book,)
            ):
                pages = [
                    r[0]
                    for r in db.execute(
                        "SELECT text FROM pages WHERE source=? ORDER BY number", (src["id"],)
                    )
                ]
                hints = {}
                if strategy == "structure" and src["kind"] in {"docx", "pptx"}:
                    raw = db.execute(
                        "SELECT data FROM sources WHERE id=?", (src["id"],)
                    ).fetchone()[0]
                    _, hints = office_text(src["kind"], raw)
                    if src["kind"] == "docx":
                        hints = map_docx_headings(pages, hints)
                self._index(
                    db, book, src["id"], src["title"], src["kind"], pages, hints, strategy, rowids
                )
            db.execute("UPDATE books SET chunking=? WHERE id=?", (strategy, book))

    def _index(self, db, book, source, title, kind, pages, hints, strategy, rowids=None):
        def insert(number, excerpt):
            return db.execute(
                "INSERT INTO passages(rowid,words,book,source,page,excerpt) VALUES(?,?,?,?,?,?)",
                (
                    next(rowids) if rowids is not None else None,
                    " ".join(tokens(title + " " + excerpt)),
                    book,
                    source,
                    number,
                    excerpt,
                ),
            ).lastrowid

        if strategy == "fixed":
            for number, page in enumerate(pages, 1):
                for i in range(0, len(page), 950):
                    if excerpt := page[i : i + 1100].strip():
                        insert(number, excerpt)
            return
        for number, chunk in study_chunks.split_pages(pages, kind, hints):
            pid = insert(number, pages[number - 1][chunk.start : chunk.end])
            db.execute(
                "INSERT INTO passage_details VALUES(?,?)",
                (pid, json.dumps(asdict(chunk), ensure_ascii=False)),
            )

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def snapshot(self, book=None):
        with self.db() as db:
            books = [dict(r) for r in db.execute("SELECT * FROM books ORDER BY id DESC")]
            if book is None and books:
                book = books[0]["id"]
            if book is not None and not any(b["id"] == book for b in books):
                raise ValueError("找不到这本笔记本。")
            sources = db.execute(
                "SELECT id,title,kind,origin,pages,searchable FROM sources "
                "WHERE book=? ORDER BY id",
                (book,),
            )
            lessons = db.execute("SELECT * FROM lessons WHERE book=? ORDER BY id", (book,))
            return dict(
                books=books,
                book=book,
                modes=list(MODES),
                retrieval=self.retrieval,
                research=list(RESEARCH),
                sources=list(map(dict, sources)),
                lessons=[dict(r) | {"refs": json.loads(r["refs"])} for r in lessons],
            )

    def create(self, title):
        if not title.strip() or len(title) > 180:
            raise ValueError("笔记本名称需为 1 至 180 个字符。")
        with self.db() as db:
            return db.execute(
                "INSERT INTO books(title,mode,chunking) VALUES(?,?,?)",
                (title.strip(), "互动家教", self.chunking),
            ).lastrowid

    def mode(self, book, mode):
        if mode not in MODES and mode not in RESEARCH:
            raise ValueError("未知教学方式。")
        with self.db() as db:
            db.execute("UPDATE books SET mode=? WHERE id=?", (mode, book))

    def add(self, book, title, kind, data, origin=""):
        if not data or len(data) > MAX_FILE:
            raise ValueError("文件为空或超过 32 MiB。")
        digest = hashlib.sha256(data).hexdigest()
        with self.db() as db:
            strategy = self._book_chunking(db, book)
        pages, hints = document_parts(kind, data, strategy)
        if not pages or sum(map(len, pages)) > 4_000_000:
            raise ValueError("资料为空或正文超过 400 万字符。")
        with self.db() as db:
            row = db.execute(
                """INSERT INTO sources(book,title,kind,origin,digest,data,pages,searchable)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(book,digest) DO NOTHING RETURNING id""",
                (
                    book,
                    title,
                    kind,
                    origin,
                    digest,
                    data,
                    len(pages),
                    any(p.strip() for p in pages),
                ),
            ).fetchone()
            if not row:
                return db.execute(
                    "SELECT id FROM sources WHERE book=? AND digest=?", (book, digest)
                ).fetchone()[0]
            source = row[0]
            for number, page in enumerate(pages, 1):
                db.execute("INSERT INTO pages VALUES(?,?,?)", (source, number, page))
            self._index(db, book, source, title, kind, pages, hints, self._book_chunking(db, book))
            return source

    def read(self, book, source, number, pixel_width=None):
        with self.db() as db:
            row = db.execute(
                """SELECT title,kind,pages,text FROM sources s JOIN pages p
                ON p.source=s.id WHERE book=? AND s.id=? AND number=?""",
                (book, source, number),
            ).fetchone()
            if not row:
                raise ValueError("找不到资料或页码。")
            result = dict(row)
            note = db.execute(
                "SELECT note FROM reading_notes WHERE source=? AND number=?", (source, number)
            ).fetchone()
            result["note"] = note[0] if note else ""
            if row["kind"] == "pdf":
                data = db.execute("SELECT data FROM sources WHERE id=?", (source,)).fetchone()[0]
                with PDF_LOCK, pdfium.PdfDocument(data) as doc, closing(doc[number - 1]) as page:
                    width, height = page.get_size()
                    if pixel_width is None:
                        scale = min(2.5, 1800 / max(width, height))
                    else:
                        if type(pixel_width) is not int or pixel_width < 1:
                            raise ValueError("预览宽度无效。")
                        scale = min(
                            pixel_width / width,
                            4096 / max(width, height),
                            (10_000_000 / (width * height)) ** 0.5,
                        )
                    with closing(page.render(scale=scale)) as bitmap:
                        output = io.BytesIO()
                        bitmap.to_pil().convert("RGB").save(output, format="PNG")
                        result["image"] = base64.b64encode(output.getvalue()).decode("ascii")
            return result

    def annotate(self, book, source, page, note):
        if not isinstance(note, str) or len(note) > 16000:
            raise ValueError("页笔记最多支持 16000 个字符。")
        with self.db() as db:
            valid = db.execute(
                "SELECT 1 FROM pages JOIN sources ON sources.id=pages.source "
                "WHERE book=? AND source=? AND number=?",
                (book, source, page),
            ).fetchone()
            if not valid:
                raise ValueError("找不到资料或页码。")
            db.execute("INSERT OR REPLACE INTO reading_notes VALUES(?,?,?)", (source, page, note))

    def retrieve(self, book, query, source=None, *, semantic_query=None):
        terms = list(dict.fromkeys(tokens(query)))[:80]
        filters = "p.book=?"
        args = [book]
        if source is not None:
            filters += " AND p.source=?"
            args.append(source)
        select = """SELECT s.id AS source,s.title,s.kind,s.origin,p.page,p.excerpt,d.metadata
                    FROM passages p JOIN sources s ON s.id=p.source
                    LEFT JOIN passage_details d ON d.passage=p.rowid WHERE """
        expression = " OR ".join('"' + t + '"' for t in terms)
        with self.db() as db:
            if self.retrieval == "hybrid":
                dense = embeddings.dense_ranking(db, filters, args, semantic_query or query)
                lexical = (
                    [
                        row[0]
                        for row in db.execute(
                            "SELECT p.rowid FROM passages p WHERE "
                            + filters
                            + " AND passages MATCH ? ORDER BY rank, p.rowid LIMIT ?",
                            (*args, expression, embeddings.DEPTH),
                        )
                    ]
                    if terms
                    else []
                )
                best = embeddings.fuse(lexical, dense)
                return [
                    reference(
                        db.execute(select + filters + " AND p.rowid=?", (*args, pid)).fetchone()
                    )
                    for pid in best
                ]
            if terms:
                matches = db.execute(
                    select + filters + " AND passages MATCH ? ORDER BY rank LIMIT 6",
                    (*args, expression),
                ).fetchall()
                if matches:
                    return list(map(reference, matches))
            # A request like "start the lesson" can have no vocabulary in common with a paper.
            rows = db.execute(
                "SELECT * FROM (SELECT r.*, row_number() OVER "
                "(PARTITION BY source ORDER BY page) AS n FROM ("
                + select
                + filters
                + ") r) ORDER BY n,source LIMIT 6",
                args,
            )
            return [reference({k: r[k] for k in r.keys() if k != "n"}) for r in rows]

    def record(self, book, question, answer, mode, refs):
        with self.db() as db:
            db.execute(
                "INSERT INTO lessons(book,question,answer,mode,refs) VALUES(?,?,?,?,?)",
                (book, question, answer, mode, json.dumps(refs, ensure_ascii=False)),
            )

    def lesson(self, book, lesson):
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM lessons WHERE book=? AND id=?", (book, lesson)
            ).fetchone()
            if not row:
                raise ValueError("找不到这次问答。")
            return dict(row)
