#!/usr/bin/env python3
"""
人民日报电子版抓取脚本

用法: python3 scraper.py [日期YYYYMMDD]
      不传日期则抓取当天

产出 (output/YYYYMMDD/):
  人民日报_YYYY年MM月DD日_报纸版.pdf  — 原版报纸：各版PDF拼合
  人民日报_YYYY年MM月DD日_文字版.pdf  — 文字版PDF：含版面/文章双级书签
"""

import sys
import re
import time
from io import BytesIO
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from html.parser import HTMLParser

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_JUSTIFY
from reportlab.platypus import (
    BaseDocTemplate, Frame, PageTemplate, Paragraph,
    Spacer, PageBreak, Flowable, Image, NextPageTemplate,
)
from PIL import Image as PILImage
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from pypdf import PdfWriter, PdfReader

# ── 字体 ──────────────────────────────────────────────────────────────────────
_FONT_PATHS = [
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
]
FONT_NAME = "CJK"
for _p in _FONT_PATHS:
    if Path(_p).exists():
        pdfmetrics.registerFont(TTFont(FONT_NAME, _p, subfontIndex=0))
        break

# ── 常量 ──────────────────────────────────────────────────────────────────────
BASE_HTTP  = "http://paper.people.com.cn"
BASE_HTTPS = "https://paper.people.com.cn"
LAYOUT_TPL = "/rmrb/pc/layout/{date}/node_{node:02d}.html"
DELAY      = 0.6
MAX_NODES  = 24  # 最多尝试抓几版（超出会404，自动跳过）

W, H = A4  # 595 × 842


# ══════════════════════════════════════════════════════════════════════════════
# 网络工具
# ══════════════════════════════════════════════════════════════════════════════

def fetch(url: str, binary: bool = False):
    req = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": BASE_HTTPS,
        },
    )
    with urlopen(req, timeout=20) as r:
        data = r.read()
    if binary:
        return data
    charset = r.headers.get_content_charset() or "utf-8"
    return data.decode(charset, errors="replace")


# ══════════════════════════════════════════════════════════════════════════════
# HTML 解析
# ══════════════════════════════════════════════════════════════════════════════

class NodeParser(HTMLParser):
    """从版面页解析文章链接、标题和 PDF 下载 URL。"""

    def __init__(self):
        super().__init__()
        self.pdf_url   = None   # 本版 PDF（UUID 链接）
        self.node_name = ""     # 如 "01版：要闻"
        self.articles  = []     # [{title, href}]
        self._in_a = False
        self._cur_href = None
        self._cur_text = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        href = d.get("href", "")
        if tag == "a":
            if href.endswith(".pdf") and "attachement" in href:
                self.pdf_url = href
            elif "content" in href and href.endswith(".html"):
                self._in_a = True
                self._cur_href = href
                self._cur_text = []

    def handle_endtag(self, tag):
        if tag == "a" and self._in_a:
            title = "".join(self._cur_text).strip()
            if title and self._cur_href:
                self.articles.append({"title": title, "href": self._cur_href})
            self._in_a = False
            self._cur_href = None

    def handle_data(self, data):
        if self._in_a:
            self._cur_text.append(data)


_NOISE_RE = re.compile(
    r"^(人民日报\s*\d{4}年|第\d+版|Mon|Tue|Wed|Thu|Fri|Sat|Sun)", re.I
)

class ArticleParser(HTMLParser):
    """从文章详情页提取正文段落。"""

    def __init__(self):
        super().__init__()
        self.paragraphs = []
        self._in_p   = False
        self._skip_p = False
        self._buf    = []

    def handle_starttag(self, tag, attrs):
        if tag == "p":
            cls = dict(attrs).get("class", "")
            # 有 class 的 <p> 通常是导航/日期栏，跳过
            self._skip_p = bool(cls)
            self._in_p   = not self._skip_p
            self._buf    = []

    def handle_endtag(self, tag):
        if tag == "p":
            if self._in_p:
                text = "".join(self._buf).strip()
                # 过滤噪音：太短、版面标识、日期导航行
                if len(text) > 5 and not _NOISE_RE.search(text):
                    self.paragraphs.append(text)
            self._in_p   = False
            self._skip_p = False

    def handle_data(self, data):
        if self._in_p:
            self._buf.append(data)


# ══════════════════════════════════════════════════════════════════════════════
# 抓取逻辑
# ══════════════════════════════════════════════════════════════════════════════

def date_path(date_str: str) -> str:
    dt = datetime.strptime(date_str, "%Y%m%d")
    return dt.strftime("%Y%m/%d")


def scrape_node(dp: str, node: int) -> dict | None:
    url = BASE_HTTPS + LAYOUT_TPL.format(date=dp, node=node)
    try:
        html = fetch(url)
    except Exception as e:
        if "404" in str(e) or "403" in str(e):
            return None
        print(f"  [warn] node_{node:02d}: {e}")
        return None

    parser = NodeParser()
    parser.feed(html)

    # 版名：从 <title> 或页面文本推断
    m = re.search(r"第0*(\d+)版[：:]?\s*([^\s<]{1,10})", html)
    if m:
        node_name = f"{int(m.group(1)):02d}版：{m.group(2)}"
    else:
        node_name = f"{node:02d}版"

    # 补全 PDF URL（相对于版面页 URL 解析）
    pdf_url = None
    if parser.pdf_url:
        pdf_url = urljoin(url, parser.pdf_url)

    # 补全文章 URL
    seen, articles = set(), []
    for art in parser.articles:
        full = urljoin(url, art["href"])
        if full not in seen:
            seen.add(full)
            articles.append({"title": art["title"], "url": full})

    return {
        "node": node,
        "name": node_name,
        "pdf_url": pdf_url,
        "articles": articles,
    }


def scrape_article(url: str) -> list[str]:
    try:
        html = fetch(url)
        p = ArticleParser()
        p.feed(html)
        # 去重（正文末尾常有完整重复）
        seen, unique = set(), []
        for para in p.paragraphs:
            key = para[:40]
            if key not in seen:
                seen.add(key)
                unique.append(para)
        # 去掉版面标识行及日期导航行（双重保险）
        unique = [s for s in unique if not _NOISE_RE.search(s)]
        return unique
    except Exception as e:
        return [f"[抓取失败: {e}]"]


# ══════════════════════════════════════════════════════════════════════════════
# 产物 1：合并扫描版 PDF
# ══════════════════════════════════════════════════════════════════════════════

def build_scan_pdf(nodes: list[dict], out_path: Path) -> int:
    """下载各版 PDF 并合并，返回成功合并的版数。"""
    writer = PdfWriter()
    merged = 0

    for nd in nodes:
        if not nd.get("pdf_url"):
            print(f"    [{nd['name']}] 无 PDF 链接，跳过")
            continue
        try:
            data = fetch(nd["pdf_url"], binary=True)
            reader = PdfReader(BytesIO(data))
            # 添加书签指向本版第一页
            start_page = len(writer.pages)
            for page in reader.pages:
                writer.add_page(page)
            writer.add_outline_item(nd["name"], start_page)
            merged += 1
            print(f"    [{nd['name']}] {len(reader.pages)}页 ✓")
        except Exception as e:
            print(f"    [{nd['name']}] 下载失败: {e}")
        time.sleep(DELAY)

    if merged:
        with open(out_path, "wb") as f:
            writer.write(f)

    return merged


# ══════════════════════════════════════════════════════════════════════════════
# 产物 2：文字版 PDF（含书签）
# ══════════════════════════════════════════════════════════════════════════════

class _Bookmark(Flowable):
    """插入一个 PDF 书签锚点。"""
    def __init__(self, key: str, title: str, level: int = 0):
        super().__init__()
        self.key   = key
        self.title = title
        self.level = level
        self.width = self.height = 0

    def draw(self):
        c = self.canv
        c.bookmarkPage(self.key)
        c.addOutlineEntry(self.title, self.key, level=self.level, closed=self.level > 0)


def _styles() -> dict:
    base = dict(fontName=FONT_NAME, leading=20)
    return {
        "cover_title": ParagraphStyle("cover_title",
            fontName=FONT_NAME, fontSize=36, leading=48,
            textColor="#C00000", alignment=TA_CENTER),
        "cover_sub": ParagraphStyle("cover_sub",
            fontName=FONT_NAME, fontSize=18, leading=26, alignment=TA_CENTER),
        "node_head": ParagraphStyle("node_head",
            fontName=FONT_NAME, fontSize=22, leading=30,
            textColor="#C00000", spaceAfter=6),
        "article_title": ParagraphStyle("article_title",
            fontName=FONT_NAME, fontSize=15, leading=22,
            textColor="#1A1A8C", spaceBefore=14, spaceAfter=4),
        "body": ParagraphStyle("body",
            fontName=FONT_NAME, fontSize=11, leading=19,
            alignment=TA_JUSTIFY, firstLineIndent=22),
        "footer": ParagraphStyle("footer",
            fontName=FONT_NAME, fontSize=9, leading=12,
            textColor="#888888", alignment=TA_CENTER),
    }


# 布局常量：左边 3/4 正文，右边 1/4 笔记区
_L_MARGIN  = 2.0 * cm
_R_MARGIN  = 1.5 * cm
_T_MARGIN  = 1.8 * cm
_B_MARGIN  = 1.8 * cm
_NOTE_FRAC = 0.25          # 右侧笔记区占页宽比例
_DIV_GAP   = 6             # 虚线与正文区、页眉/页脚线的留白（pt）
_DIV_X     = W - _R_MARGIN - (W - _L_MARGIN - _R_MARGIN) * _NOTE_FRAC
_TEXT_W    = _DIV_X - _L_MARGIN - _DIV_GAP   # 正文框右侧留一点间距
_TEXT_H    = H - _T_MARGIN - _B_MARGIN


def _make_header_footer(date_str: str):

    def _draw(canvas, doc):
        canvas.saveState()

        y_top    = H - _T_MARGIN + 6
        y_bottom = _B_MARGIN - 6

        # ── 页眉红线（横跨整页）──────────────────────────────────
        canvas.setStrokeColorRGB(0.8, 0.1, 0.1)
        canvas.setLineWidth(0.6)
        canvas.line(_L_MARGIN, y_top, W - _R_MARGIN, y_top)

        # 页眉文字：左边"人民日报"，右边日期
        canvas.setFont(FONT_NAME, 8.5)
        canvas.setFillColorRGB(0.4, 0.4, 0.4)
        date_label = date_str[:4] + "年" + date_str[4:6] + "月" + date_str[6:] + "日"
        canvas.drawString(_L_MARGIN, y_top + 4, "人民日报")
        canvas.drawRightString(W - _R_MARGIN, y_top + 4, date_label)

        # ── 页脚线：中间留缺口放页码 ──────────────────────────────
        page_label = f"  {doc.page}  "
        canvas.setFont(FONT_NAME, 8.5)
        label_w = canvas.stringWidth(page_label, FONT_NAME, 8.5)
        gap = label_w + 6          # 缺口宽度比文字略宽
        mid = W / 2

        canvas.setStrokeColorRGB(0.75, 0.75, 0.75)
        canvas.setLineWidth(0.5)
        canvas.line(_L_MARGIN, y_bottom, mid - gap / 2, y_bottom)
        canvas.line(mid + gap / 2, y_bottom, W - _R_MARGIN, y_bottom)

        canvas.setFillColorRGB(0.4, 0.4, 0.4)
        canvas.drawCentredString(mid, y_bottom - 3.5, page_label)

        # ── 正文/笔记区虚线分割线（与页眉/页脚各留 _DIV_GAP）───
        canvas.setStrokeColorRGB(0.55, 0.55, 0.55)
        canvas.setLineWidth(0.5)
        canvas.setDash([3, 4])
        canvas.line(_DIV_X, y_bottom + _DIV_GAP, _DIV_X, y_top - _DIV_GAP)
        canvas.setDash()

        canvas.restoreState()

    return _draw


def build_text_pdf(date_str: str, nodes: list[dict], out_path: Path):
    st = _styles()

    # 封面模板：全页无装饰
    cover_frame = Frame(2 * cm, 2 * cm, W - 4 * cm, H - 4 * cm, id="cover")
    cover_tmpl  = PageTemplate(id="cover", frames=[cover_frame])

    # 正文模板：3/4 正文 + 1/4 笔记区
    text_frame = Frame(_L_MARGIN, _B_MARGIN, _TEXT_W, _TEXT_H, id="main")
    text_tmpl  = PageTemplate(
        id="normal",
        frames=[text_frame],
        onPage=_make_header_footer(date_str),
    )

    doc = BaseDocTemplate(
        str(out_path),
        pagesize=A4,
        pageTemplates=[cover_tmpl, text_tmpl],
        title=f"人民日报 {date_str[:4]}年{date_str[4:6]}月{date_str[6:]}日",
        author="paper.people.com.cn",
        subject="人民日报电子版文字版",
    )

    story = []

    # 封面（全页模板）
    dt = datetime.strptime(date_str, "%Y%m%d")
    logo_path = Path(__file__).parent / "image.png"
    logo_el = _make_logo(logo_path, width=12 * cm)
    story += [
        NextPageTemplate("normal"),   # 封面翻页后切换到正文模板
        Spacer(1, 5 * cm),
        logo_el,
        Spacer(1, 1.5 * cm),
        Paragraph(dt.strftime("%Y年%m月%d日"), st["cover_sub"]),
        Spacer(1, 0.5 * cm),
        Paragraph(f"共 {len(nodes)} 个版面", st["cover_sub"]),
        PageBreak(),
    ]

    for nd in nodes:
        # 版面书签（一级）
        bk_node = f"node_{nd['node']:02d}"
        story.append(_Bookmark(bk_node, nd["name"], level=0))
        story.append(Paragraph(nd["name"], st["node_head"]))
        story.append(Spacer(1, 0.3 * cm))

        for i, art in enumerate(nd["articles"]):
            # 文章书签（二级）
            bk_art = f"{bk_node}_art{i}"
            story.append(_Bookmark(bk_art, art["title"], level=1))
            story.append(Paragraph(_esc(art["title"]), st["article_title"]))

            for para in art.get("paragraphs", []):
                story.append(Paragraph(_esc(para), st["body"]))

            story.append(Spacer(1, 0.4 * cm))

        story.append(PageBreak())

    doc.build(story)


def _make_logo(path: Path, width: float) -> Image:
    """裁掉白边后居中返回 reportlab Image。"""
    img = PILImage.open(path).convert("RGBA")
    # 白色/透明背景裁剪
    bg = PILImage.new("RGBA", img.size, (255, 255, 255, 255))
    diff = PILImage.fromarray(
        __import__("numpy").abs(
            __import__("numpy").array(img, dtype=int) -
            __import__("numpy").array(bg, dtype=int)
        ).astype("uint8")
    )
    bbox = diff.convert("L").point(lambda p: 255 if p > 10 else 0).getbbox()
    if bbox:
        pad = 20
        bbox = (
            max(0, bbox[0] - pad), max(0, bbox[1] - pad),
            min(img.width, bbox[2] + pad), min(img.height, bbox[3] + pad),
        )
        img = img.crop(bbox)
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    ratio = img.height / img.width
    return Image(buf, width=width, height=width * ratio, hAlign="CENTER")


def _esc(text: str) -> str:
    """reportlab XML 转义。"""
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


# ══════════════════════════════════════════════════════════════════════════════
# 主程序
# ══════════════════════════════════════════════════════════════════════════════

def main():
    date_str = sys.argv[1] if len(sys.argv) > 1 else datetime.now().strftime("%Y%m%d")
    try:
        datetime.strptime(date_str, "%Y%m%d")
    except ValueError:
        print(f"日期格式错误，应为 YYYYMMDD，收到: {date_str}")
        sys.exit(1)

    dp = date_path(date_str)
    dt = datetime.strptime(date_str, "%Y%m%d")
    print(f"\n人民日报 {dt.strftime('%Y年%m月%d日')}\n{'='*50}")

    out_dir = Path(__file__).parent / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── Step 1: 抓版面列表 ───────────────────────────────────────────────────
    print("\n[1/3] 抓取版面列表…")
    nodes = []
    for node in range(1, MAX_NODES + 1):
        nd = scrape_node(dp, node)
        if nd is None:
            break
        nodes.append(nd)
        art_count = len(nd["articles"])
        pdf_mark = "✓" if nd["pdf_url"] else "✗"
        print(f"  {nd['name']:16s} {art_count}篇  PDF:{pdf_mark}")
        time.sleep(DELAY * 0.5)

    if not nodes:
        print("未找到任何版面，请检查日期或网络。")
        sys.exit(1)

    # ── Step 2: 抓文章正文 ───────────────────────────────────────────────────
    print(f"\n[2/3] 抓取 {sum(len(n['articles']) for n in nodes)} 篇文章正文…")
    for nd in nodes:
        for art in nd["articles"]:
            paras = scrape_article(art["url"])
            art["paragraphs"] = paras
            title_preview = art["title"][:28] + ("…" if len(art["title"]) > 28 else "")
            print(f"  ✓ {title_preview}")
            time.sleep(DELAY)

    # ── Step 3a: 合并扫描版 PDF ──────────────────────────────────────────────
    date_label = f"{date_str[:4]}年{date_str[4:6]}月{date_str[6:]}日"
    scan_pdf = out_dir / f"人民日报_{date_label}_报纸版.pdf"
    print(f"\n[3a/3] 下载并合并扫描版 PDF → {scan_pdf.name}")
    merged = build_scan_pdf(nodes, scan_pdf)
    if merged:
        print(f"  合并了 {merged} 个版面")
    else:
        print("  扫描版 PDF 全部失败，跳过")

    # ── Step 3b: 生成文字版 PDF ──────────────────────────────────────────────
    text_pdf = out_dir / f"人民日报_{date_label}_文字版.pdf"
    print(f"\n[3b/3] 生成文字版 PDF → {text_pdf.name}")
    build_text_pdf(date_str, nodes, text_pdf)


    print(f"\n{'='*50}")
    print(f"完成！输出目录: {out_dir}")
    if merged:
        print(f"  扫描版: {scan_pdf.name}  ({scan_pdf.stat().st_size // 1024} KB)")
    print(f"  文字版: {text_pdf.name}  ({text_pdf.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
