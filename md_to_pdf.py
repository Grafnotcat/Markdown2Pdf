#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""md_to_pdf.py — Markdown (+встроенный HTML) → PDF: GUI + CLI.

Движки с автоподбором: WeasyPrint → Playwright(Chromium) → системный Chrome/Edge.
Сам ставит pip-зависимости, сам находит GTK и правит PATH, лечит типовые поломки WeasyPrint.
Полная инструкция и решение проблем:  python md_to_pdf.py --help-full
"""
from __future__ import annotations
import argparse, base64, importlib, importlib.util, json, mimetypes, os, platform, queue
import re, shutil, struct, subprocess, sys, tempfile, threading, time, traceback, webbrowser
from dataclasses import dataclass, asdict
from pathlib import Path

APP, VER = "Markdown → PDF", "1.0"
CFG = Path.home() / ".md2pdf.json"
IS_WIN, IS_MAC, IS_LINUX = os.name == "nt", sys.platform == "darwin", sys.platform.startswith("linux")
BITS = struct.calcsize("P") * 8
NOWIN = {"creationflags": 0x08000000} if IS_WIN else {}   # CREATE_NO_WINDOW
GTK_URL = "https://github.com/tschoonj/GTK-for-Windows-Runtime-Environment-Installer/releases"
_sink = None


def log(m=""):
    if _sink:
        try:
            _sink(str(m)); return
        except Exception:
            pass
    print(m, flush=True)


# ------------------------------- 1. зависимости ----------------------------------
DEPS = {"markdown": ("markdown", "Markdown → HTML", 1),
        "pymdownx": ("pymdown-extensions", "~~del~~, задачи, superfences", 1),
        "pygments": ("Pygments", "подсветка кода", 1),
        "bs4": ("beautifulsoup4", "картинки и анализ таблиц", 1),
        "weasyprint": ("weasyprint", "движок №1 (печатный CSS)", 0),
        "playwright": ("playwright", "движок Chromium", 0)}
IN_VENV = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
_cache: dict = {}


def have(mod: str) -> bool:
    try:
        return importlib.util.find_spec(mod) is not None
    except Exception:
        return False


def pip_install(specs, upgrade=False) -> bool:
    """Установка с перебором стратегий: обычная → --user → --break-system-packages (PEP 668)."""
    specs = [specs] if isinstance(specs, str) else list(specs)
    if not have("pip"):
        try:
            import ensurepip; ensurepip.bootstrap()
        except Exception as e:
            log(f"[!] pip недоступен: {e}"); return False
    b = [sys.executable, "-m", "pip", "install", "--no-input", "--disable-pip-version-check"]
    if upgrade:
        b += ["--upgrade"]
    tries = [b] + ([] if IN_VENV else [b + ["--user"]]) + \
            [b + ["--break-system-packages"], b + ["--user", "--break-system-packages"]]
    out = ""
    for t in tries:
        log("  $ " + " ".join(t + specs))
        try:
            p = subprocess.run(t + specs, capture_output=True, text=True, errors="replace", **NOWIN)
        except Exception as e:
            out = str(e); continue
        if p.returncode == 0:
            log("  ✔ установлено: " + ", ".join(specs))
            importlib.invalidate_caches(); _cache.clear(); return True
        out = ((p.stdout or "") + (p.stderr or ""))[-900:]
    log(f"  ✘ не удалось установить {specs}:\n{out}")
    return False


def install_deps(engine_too=True):
    miss = [pip for m, (pip, _, req) in DEPS.items() if req and not have(m)]
    if miss:
        log("[deps] не хватает: " + ", ".join(miss)); pip_install(miss)
    if engine_too and not have("weasyprint"):
        log("[deps] ставлю WeasyPrint…"); pip_install("weasyprint")


def fix_weasyprint():
    """Лечит рассинхрон версий weasyprint/pydyf и битую установку."""
    log("[fix] переустановка WeasyPrint и его зависимостей…")
    pip_install(["weasyprint", "pydyf", "tinycss2", "cssselect2", "Pillow", "fonttools",
                 "cffi", "pyphen"], upgrade=True)


def install_playwright() -> bool:
    if not have("playwright") and not pip_install("playwright"):
        return False
    log("[playwright] качаю Chromium (нужен интернет, ~150 МБ)…")
    p = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                       capture_output=True, text=True, errors="replace", **NOWIN)
    log(((p.stdout or "") + (p.stderr or ""))[-800:]); _cache.clear()
    return p.returncode == 0


# --------------------------- 2. системное окружение ------------------------------
GTK_MARKS = ("libgobject-2.0-0.dll", "libgobject-2.0.dll", "libpango-1.0-0.dll")


def find_gtk() -> Path | None:
    """Каталог GTK3 Runtime — он нужен WeasyPrint в Windows."""
    if not IS_WIN:
        return None
    for s in (os.environ.get("WEASYPRINT_DLL_DIRECTORIES", "").split(os.pathsep) +
              [r"C:\Program Files\GTK3-Runtime Win64\bin", r"C:\Program Files (x86)\GTK3-Runtime Win32\bin",
               os.path.expandvars(r"%LOCALAPPDATA%\Programs\GTK3-Runtime Win64\bin"),
               os.path.expandvars(r"%USERPROFILE%\scoop\apps\gtk3\current\bin"),
               r"C:\msys64\mingw64\bin", r"C:\msys64\ucrt64\bin", r"C:\GTK\bin"] +
              os.environ.get("PATH", "").split(os.pathsep)):
        try:
            d = Path(s)
            if s and d.is_dir() and any((d / m).exists() for m in GTK_MARKS):
                return d
        except Exception:
            pass
    return None


def apply_gtk(d: Path):
    """PATH + add_dll_directory + WEASYPRINT_DLL_DIRECTORIES для текущего процесса."""
    s = str(d); _cache.clear()
    os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
    prev = os.environ.get("WEASYPRINT_DLL_DIRECTORIES", "")
    os.environ["WEASYPRINT_DLL_DIRECTORIES"] = s + ((os.pathsep + prev) if prev else "")
    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(s)
        except Exception as e:
            log(f"[gtk] add_dll_directory: {e}")


def persist_path(d: Path) -> bool:
    """Постоянный PATH пользователя (Windows) без порчи старого значения."""
    if not IS_WIN:
        log("[path] вне Windows правьте ~/.profile или ~/.zshrc"); return False
    ps = ("$p=[Environment]::GetEnvironmentVariable('Path','User'); $d='%s'; "
          "if ($p -split ';' -notcontains $d) { [Environment]::SetEnvironmentVariable("
          "'Path',($d+';'+$p),'User'); 'ADDED' } else { 'ALREADY' }") % d
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                           capture_output=True, text=True, errors="replace", **NOWIN)
        log("[path] " + (p.stdout or p.stderr).strip()); return p.returncode == 0
    except Exception as e:
        log(f"[path] {e}"); return False


def fix_macos_dyld():
    """macOS читает DYLD_FALLBACK_LIBRARY_PATH только при старте → перезапускаем себя."""
    if not IS_MAC or os.environ.get("MD2PDF_REEXEC") == "1":
        return
    libs = [p for p in ("/opt/homebrew/lib", "/usr/local/lib")
            if Path(p).is_dir() and any(Path(p).glob("libgobject-2.0*"))]
    cur = os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "")
    need = [p for p in libs if p not in cur.split(os.pathsep)]
    if not need:
        return
    env = dict(os.environ, MD2PDF_REEXEC="1",
               DYLD_FALLBACK_LIBRARY_PATH=os.pathsep.join(need + ([cur] if cur else [])))
    try:
        os.execve(sys.executable, [sys.executable] + sys.argv, env)
    except Exception as e:
        log(f"[macos] перезапуск не удался: {e}")


def probe_weasyprint() -> tuple[bool, str]:
    """Пробный импорт в дочернем процессе: не ломает и не засоряет текущий."""
    if "wp" in _cache:
        return _cache["wp"]
    if not have("weasyprint"):
        res = (False, "не установлен (pip install weasyprint)")
    else:
        try:
            p = subprocess.run([sys.executable, "-c", "import weasyprint;print(weasyprint.__version__)"],
                               capture_output=True, text=True, errors="replace", timeout=180,
                               env=os.environ.copy(), **NOWIN)
            res = (True, p.stdout.strip()) if p.returncode == 0 else \
                  (False, (p.stderr or "").strip().splitlines()[-1] if p.stderr else "ошибка импорта")
        except Exception as e:
            res = (False, str(e))
    _cache["wp"] = res
    return res


def find_browser() -> str | None:
    """Уже установленный Chrome/Edge/Chromium (в Windows Edge есть почти всегда)."""
    for n in ("chrome", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
              "msedge", "microsoft-edge", "brave"):
        p = shutil.which(n)
        if p:
            return p
    c = []
    if IS_WIN:
        for b in (os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""),
                  os.environ.get("LOCALAPPDATA", "")):
            if b:
                c += [str(Path(b) / r"Microsoft\Edge\Application\msedge.exe"),
                      str(Path(b) / r"Google\Chrome\Application\chrome.exe")]
    elif IS_MAC:
        c += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
              "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    return next((x for x in c if Path(x).exists()), None)


def playwright_ready() -> bool:
    if not have("playwright"):
        return False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


def autofix(verbose=True) -> dict:
    """Единая точка «починить всё, что можно починить автоматически»."""
    fix_macos_dyld()
    info = {}
    if IS_WIN:
        d = find_gtk(); info["gtk"] = str(d) if d else None
        if d:
            apply_gtk(d)
            if verbose:
                log(f"[gtk] подключён: {d}")
        elif verbose and have("weasyprint"):
            log("[gtk] GTK3 Runtime не найден → WeasyPrint не заработает (см. --help-full)")
    ok, v = probe_weasyprint()
    info["weasyprint"] = v if ok else None
    if verbose and not ok and have("weasyprint"):
        log(f"[weasyprint] импорт не удался: {v}")
    info["browser"] = find_browser()
    return info


# --------------------------------- 3. настройки -----------------------------------
SIZES = ["A4", "A3", "A5", "Letter", "Legal"]
ENGINES = ["auto", "weasyprint", "playwright", "browser"]
STYLES = ["friendly", "default", "vs", "xcode", "tango", "bw", "monokai", "github-dark"]
FONTS = ["DejaVu Sans, Segoe UI, Arial, sans-serif", "Segoe UI, Roboto, Arial, sans-serif",
         "Georgia, DejaVu Serif, Times New Roman, serif", "PT Sans, DejaVu Sans, sans-serif",
         "Noto Sans, Noto Sans CJK SC, DejaVu Sans, sans-serif"]
MONOS = ["DejaVu Sans Mono, Consolas, Menlo, monospace", "Cascadia Mono, Consolas, monospace",
         "JetBrains Mono, Fira Code, monospace"]


@dataclass
class Opt:
    engine: str = "auto"; out_dir: str = ""; merge: bool = False; merge_name: str = "merged.pdf"
    open_after: bool = True; overwrite: bool = True
    page_size: str = "A4"; landscape: bool = False
    m_top: float = 18.0; m_right: float = 16.0; m_bottom: float = 18.0; m_left: float = 16.0
    page_numbers: bool = True; header_text: str = ""
    font: str = FONTS[0]; mono: str = MONOS[0]
    font_size: float = 11.0; line_height: float = 1.45
    code_size: float = 9.0; table_size: float = 9.5; code_style: str = "friendly"
    toc: bool = False; toc_title: str = "Содержание"; h1_break: bool = False
    smarty: bool = True; tasklist: bool = True; strike: bool = True; admonition: bool = True
    nl2br: bool = False; front_matter: bool = True
    embed_images: bool = True; offline: bool = False
    table_shrink: bool = True; zebra: bool = True
    css_file: str = ""; extra_css: str = ""

    @classmethod
    def load(cls) -> "Opt":
        o = cls()
        try:
            if CFG.exists():
                for k, v in json.loads(CFG.read_text("utf-8")).items():
                    if hasattr(o, k):
                        setattr(o, k, v)
        except Exception as e:
            log(f"[cfg] {e}")
        return o

    def save(self):
        try:
            CFG.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), "utf-8")
        except Exception as e:
            log(f"[cfg] не сохранено: {e}")


# ------------------------------ 4. Markdown → HTML --------------------------------
PB_RE = re.compile(r"^\s*(?:<!--\s*(?:pagebreak|page-break|new-?page)\s*-->|\\pagebreak)\s*$", re.I | re.M)
FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n", re.S)


def read_text(p: Path) -> str:
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1251", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", "replace")


def md_to_html(text: str, o: Opt) -> tuple[str, dict]:
    import markdown
    meta = {}
    if o.front_matter:
        m = FM_RE.match(text)
        if m:
            for ln in m.group(1).splitlines():
                if ":" in ln and not ln.lstrip().startswith("#"):
                    k, v = ln.split(":", 1); meta[k.strip().lower()] = v.strip().strip("\"'")
            text = text[m.end():]
    text = PB_RE.sub('<div class="page-break"></div>', text)
    # extra = tables, fenced_code, footnotes, attr_list, def_list, md_in_html, abbr
    ext = ["markdown.extensions.extra", "markdown.extensions.sane_lists",
           "markdown.extensions.toc", "markdown.extensions.md_in_html"]
    cfg = {"markdown.extensions.toc": {"permalink": False, "toc_depth": "2-4"}}
    for flag, name in ((o.smarty, "smarty"), (o.admonition, "admonition"), (o.nl2br, "nl2br")):
        if flag:
            ext.append("markdown.extensions." + name)
    if have("pymdownx"):
        ext += ["pymdownx.highlight", "pymdownx.superfences", "pymdownx.betterem"]
        cfg["pymdownx.highlight"] = {"use_pygments": True, "css_class": "highlight", "guess_lang": False}
        if o.tasklist:
            ext.append("pymdownx.tasklist"); cfg["pymdownx.tasklist"] = {"custom_checkbox": True}
        if o.strike:
            ext.append("pymdownx.tilde")
    else:
        ext.append("markdown.extensions.codehilite")
        cfg["markdown.extensions.codehilite"] = {"css_class": "highlight", "guess_lang": False}
    md = markdown.Markdown(extensions=ext, extension_configs=cfg, tab_length=4, output_format="html")
    body = md.convert(text)
    meta["__toc__"] = getattr(md, "toc", "") or ""
    return body, meta


def post_html(body: str, base: Path, o: Opt) -> str:
    """Картинки → base64/file://, метки широких таблиц, мягкие переносы длинных «слов»."""
    if not have("bs4"):
        return body
    from bs4 import BeautifulSoup
    s = BeautifulSoup(body, "html.parser")
    for img in s.find_all("img"):
        src = (img.get("src") or "").strip()
        if not src or src.startswith(("data:", "file:")):
            continue
        if re.match(r"^[a-z][a-z0-9+.-]*://", src, re.I):
            if o.offline:
                img.decompose()
            continue
        p = (Path(src) if Path(src).is_absolute() else base / src.replace("\\", "/")).resolve()
        if not p.exists():
            log(f"    [img] нет файла: {src}"); continue
        if o.embed_images:
            try:
                mime = mimetypes.guess_type(p.name)[0] or "image/png"
                img["src"] = "data:%s;base64,%s" % (mime, base64.b64encode(p.read_bytes()).decode())
            except Exception as e:
                log(f"    [img] {p.name}: {e}"); img["src"] = p.as_uri()
        else:
            img["src"] = p.as_uri()
    for t in s.find_all("table"):        # класс по числу столбцов → авто-уменьшение шрифта
        cols = max([sum(int(c.get("colspan", 1) or 1) for c in tr.find_all(["td", "th"]))
                    for tr in t.find_all("tr")] or [0])
        cl = t.get("class", []) + [f"cols-{cols}"]
        if o.table_shrink and cols >= 6:
            cl.append("wide" if cols < 10 else "xwide")
        t["class"] = cl
        if str(t.get("width", "")).endswith("px"):
            del t.attrs["width"]
    soft = lambda x: re.sub(r"([/\\_.,;:=&?+-])", lambda m: m.group(1) + "\u200b", x)
    for tag in s.find_all(["td", "th", "code"]):   # длинный путь/хеш не должен вылезать за поля
        if tag.name == "code" and tag.find_parent("pre"):
            continue
        lim = 28 if tag.name != "code" else 40
        for nd in list(tag.strings):
            if nd.strip() and len(max(str(nd).split(), key=len, default="")) > lim:
                nd.replace_with(soft(str(nd)))
    for tag in s.find_all("script"):
        tag.decompose()
    if o.offline:
        for tag in s.find_all(["iframe", "object", "embed"]):
            tag.decompose()
        for l in s.find_all("link"):
            if re.match(r"^https?://", l.get("href", "")):
                l.decompose()
    return str(s)


def css_of(o: Opt, engine: str) -> str:
    head, bm = "", ""
    if engine == "weasyprint":        # колонтитулы и закладки средствами CSS умеет только он
        if o.page_numbers:
            head += '@bottom-center{content:counter(page) " / " counter(pages);font-size:8.5pt;color:#777;}'
        if o.header_text:
            head += '@top-center{content:"%s";font-size:8.5pt;color:#999;}' % o.header_text.replace('"', '\\"')
        bm = "".join("h%d{bookmark-level:%d;bookmark-label:content(text);}" % (i, i) for i in range(1, 5))
    try:
        from pygments.formatters import HtmlFormatter
        pyg = HtmlFormatter(style=o.code_style).get_style_defs(".highlight")
    except Exception:
        pyg = ""
    user = Path(o.css_file).read_text("utf-8") if o.css_file and Path(o.css_file).exists() else ""
    return f"""
@page{{size:{o.page_size} {'landscape' if o.landscape else 'portrait'};
 margin:{o.m_top}mm {o.m_right}mm {o.m_bottom}mm {o.m_left}mm;{head}}}
body{{font-family:{o.font};font-size:{o.font_size}pt;line-height:{o.line_height};color:#1b1f24;
 word-wrap:break-word;overflow-wrap:break-word;}}
h1,h2,h3,h4,h5,h6{{line-height:1.25;font-weight:600;margin:1.1em 0 .5em;break-after:avoid;page-break-after:avoid;}}
h1{{font-size:1.8em;border-bottom:1.2pt solid #d8dee4;padding-bottom:.2em;}}
h2{{font-size:1.4em;border-bottom:.6pt solid #e3e7eb;padding-bottom:.15em;}}
h3{{font-size:1.18em;}} h4{{font-size:1.05em;}} h5,h6{{font-size:1em;color:#444;}}
p{{margin:0 0 .7em;orphans:2;widows:2;}} a{{color:#0b5cad;text-decoration:none;}}
hr{{border:0;border-top:.6pt solid #d8dee4;margin:1.2em 0;}}
ul,ol{{margin:0 0 .7em 1.4em;padding:0;}} li{{margin:.18em 0;}} li>p{{margin:.2em 0;}}
blockquote{{margin:.8em 0;padding:.35em .9em;color:#4b5563;background:#f8fafc;
 border-left:3pt solid #d0d7de;break-inside:avoid;}}
img{{max-width:100%;height:auto;}} figure{{margin:.8em 0;text-align:center;break-inside:avoid;}}
figcaption,caption{{font-size:.85em;color:#666;}}
code,kbd,samp{{font-family:{o.mono};font-size:{o.code_size}pt;background:#f2f4f7;padding:.1em .3em;
 border-radius:3px;white-space:pre-wrap;word-break:break-word;}}
pre{{background:#f6f8fa;border:.5pt solid #e1e4e8;border-radius:4px;padding:.55em .7em;margin:.7em 0;
 white-space:pre-wrap;word-wrap:break-word;}}
pre code{{background:transparent;padding:0;border:0;}}
/* --- таблицы: и Markdown, и HTML --- */
table{{border-collapse:collapse;width:100%;margin:.8em 0;font-size:{o.table_size}pt;table-layout:auto;
 break-inside:auto;page-break-inside:auto;}}
thead{{display:table-header-group;}}       /* шапка повторяется на каждой странице */
tfoot{{display:table-footer-group;}} tr{{break-inside:avoid;page-break-inside:avoid;}}
th,td{{border:.6pt solid #c6cdd5;padding:3.5pt 5pt;vertical-align:top;text-align:left;
 word-wrap:break-word;overflow-wrap:break-word;hyphens:auto;}}
th{{background:#eef1f5;font-weight:600;}}
{'tbody tr:nth-child(even){background:#fafbfc;}' if o.zebra else ''}
table.wide{{font-size:{max(6.5, o.table_size-1.2):.1f}pt;}} table.wide th,table.wide td{{padding:2.5pt 3.5pt;}}
table.xwide{{font-size:{max(6.0, o.table_size-2.2):.1f}pt;}} table.xwide th,table.xwide td{{padding:2pt 2.5pt;}}
table p{{margin:0;}} table code{{font-size:.92em;}}
div.table-wrapper,.md-table-scroll{{overflow:visible !important;}}
/* --- прочий HTML --- */
details{{display:block;margin:.6em 0;border:.5pt solid #dfe3e8;border-radius:4px;padding:.4em .6em;}}
summary{{font-weight:600;}} mark{{background:#fff3a3;}} center{{text-align:center;}}
sub,sup{{font-size:.75em;line-height:0;}}
.admonition{{border:.6pt solid #cfd8e3;border-left:3pt solid #4a7fb5;background:#f7f9fc;padding:.5em .8em;
 margin:.8em 0;border-radius:3px;break-inside:avoid;}}
.admonition-title{{font-weight:600;margin:0 0 .3em;}}
.task-list,.task-list-item{{list-style:none;}} input[type=checkbox]{{margin-right:.35em;}}
.footnote{{font-size:.85em;border-top:.5pt solid #dfe3e8;margin-top:1.5em;}}
.page-break{{break-after:page;page-break-after:always;height:0;}}
.doc-sep{{break-before:page;page-break-before:always;}}
nav.toc{{break-after:page;page-break-after:always;}}
nav.toc ul{{list-style:none;margin-left:.8em;}} nav.toc a{{color:#1b1f24;}}
{'h1{break-before:page;page-break-before:always;} h1:first-of-type{break-before:avoid;page-break-before:avoid;}' if o.h1_break else ''}
{bm}
{pyg}
{user}
{o.extra_css}
"""


def esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def build_html(files: list[Path], o: Opt, engine: str) -> str:
    parts, meta0 = [], {}
    for i, f in enumerate(files):
        frag, meta = md_to_html(read_text(f), o)
        frag = post_html(frag, f.parent.resolve(), o)
        meta0 = meta0 or meta
        toc = (f'<nav class="toc"><h2>{esc(o.toc_title)}</h2>{meta["__toc__"]}</nav>'
               if o.toc and meta.get("__toc__") else "")
        parts.append(f'<section class="{"doc-sep" if i else ""}">{toc}{frag}</section>')
    base = "" if o.embed_images else f'<base href="{files[0].parent.resolve().as_uri()}/">'
    title = meta0.get("title") or (files[0].stem if files else "document")
    return (f'<!DOCTYPE html>\n<html lang="{esc(meta0.get("lang", "ru"))}"><head><meta charset="utf-8">'
            f'<title>{esc(title)}</title>{base}<style>{css_of(o, engine)}</style></head><body>\n'
            + "\n".join(parts) + "\n</body></html>")


# ---------------------------------- 5. движки -------------------------------------
class EngineError(RuntimeError):
    pass


def _tmp(html: str) -> Path:
    p = Path(tempfile.mkdtemp(prefix="md2pdf_")) / "doc.html"
    p.write_text(html, "utf-8")
    return p


def e_weasyprint(html, out: Path, base: Path, o: Opt):
    autofix(verbose=False)
    try:
        from weasyprint import HTML
    except Exception as e:
        log(f"  [weasyprint] импорт в процессе не удался ({type(e).__name__}) → пробую подпроцесс")
        return _wp_sub(html, out, base)
    try:
        doc = HTML(string=html, base_url=base.as_uri() + "/")
        try:
            doc.write_pdf(str(out), presentational_hints=True)
        except TypeError:
            doc.write_pdf(str(out))              # у разных версий разные kwargs
    except TypeError as e:
        raise EngineError("несовместимые weasyprint/pydyf → кнопка «Починить WeasyPrint» "
                          f"или pip install -U weasyprint pydyf ({e})")
    except Exception as e:
        raise EngineError(f"{type(e).__name__}: {e}")


def _wp_sub(html, out: Path, base: Path):
    """План Б: тот же WeasyPrint, но в дочернем процессе с уже исправленным окружением."""
    hp = _tmp(html)
    code = ("import sys\nfrom weasyprint import HTML\nh,o,b=sys.argv[1:4]\nd=HTML(filename=h,base_url=b)\n"
            "try: d.write_pdf(o, presentational_hints=True)\nexcept TypeError: d.write_pdf(o)\n")
    p = subprocess.run([sys.executable, "-c", code, str(hp), str(out), base.as_uri() + "/"],
                       capture_output=True, text=True, errors="replace", env=os.environ.copy(), **NOWIN)
    shutil.rmtree(hp.parent, ignore_errors=True)
    if p.returncode or not out.exists():
        raise EngineError("подпроцесс: " + " | ".join((p.stderr or "").strip().splitlines()[-3:]))


def e_playwright(html, out: Path, base: Path, o: Opt):
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        raise EngineError(f"не установлен ({e})")
    hp = _tmp(html)
    try:
        with sync_playwright() as pw:
            br = pw.chromium.launch(); pg = br.new_page()
            pg.goto(hp.as_uri(), wait_until="load", timeout=60000)
            pg.emulate_media(media="print")
            pg.pdf(path=str(out), print_background=True, prefer_css_page_size=True,
                   format=o.page_size, landscape=o.landscape,
                   display_header_footer=bool(o.page_numbers or o.header_text),
                   header_template='<div style="font-size:8px;width:100%%;text-align:center;color:#999">%s</div>'
                                   % esc(o.header_text),
                   footer_template=('<div style="font-size:8px;width:100%;text-align:center;color:#777">'
                                    '<span class="pageNumber"></span> / <span class="totalPages"></span></div>'
                                    if o.page_numbers else "<div></div>"),
                   margin={"top": f"{o.m_top}mm", "right": f"{o.m_right}mm",
                           "bottom": f"{o.m_bottom}mm", "left": f"{o.m_left}mm"})
            br.close()
    except Exception as e:
        raise EngineError(str(e))
    finally:
        shutil.rmtree(hp.parent, ignore_errors=True)


def e_browser(html, out: Path, base: Path, o: Opt):
    exe = find_browser()
    if not exe:
        raise EngineError("Chrome/Edge/Chromium не найден")
    if o.page_numbers:
        log("    [browser] колонтитулы недоступны (они есть в weasyprint и playwright)")
    hp, prof = _tmp(html), tempfile.mkdtemp(prefix="md2pdf_prof_")
    args = ["--disable-gpu", "--disable-extensions", "--disable-sync", "--no-first-run",
            "--no-default-browser-check", "--disable-dev-shm-usage", "--allow-file-access-from-files",
            f"--user-data-dir={prof}", "--virtual-time-budget=10000",
            "--run-all-compositor-stages-before-draw", "--no-pdf-header-footer",
            f"--print-to-pdf={out}", hp.as_uri()]
    if IS_LINUX and hasattr(os, "geteuid") and os.geteuid() == 0:
        args.insert(0, "--no-sandbox")           # под root Chrome иначе не стартует
    err = ""
    try:
        for head in ("--headless=new", "--headless"):
            p = subprocess.run([exe, head] + args, capture_output=True, text=True,
                               errors="replace", timeout=300, **NOWIN)
            if out.exists() and out.stat().st_size:
                return
            err = ((p.stdout or "") + (p.stderr or ""))[-500:]
    except Exception as e:
        err = str(e)
    finally:
        shutil.rmtree(hp.parent, ignore_errors=True); shutil.rmtree(prof, ignore_errors=True)
    raise EngineError(f"PDF не создан: {err}")


FUNCS = {"weasyprint": e_weasyprint, "playwright": e_playwright, "browser": e_browser}
ORDER = ["weasyprint", "playwright", "browser"]


def engine_ok(n: str) -> bool:
    return {"weasyprint": lambda: probe_weasyprint()[0], "playwright": playwright_ready,
            "browser": lambda: bool(find_browser())}.get(n, lambda: False)()


def pick(req: str) -> list[str]:
    if req != "auto":
        if not engine_ok(req):
            log(f"[engine] «{req}» недоступен — попробую его, затем резервные")
        return [req] + [e for e in ORDER if e != req and engine_ok(e)]
    ok = [e for e in ORDER if engine_ok(e)]
    if not ok:
        log("[engine] НЕТ рабочих движков! «Диагностика» → «Установить библиотеки» / "
            "«Playwright+Chromium», либо установите Chrome/Edge (см. --help-full)")
        return ["weasyprint"]
    return ok


# ------------------------------- 6. конвертация -----------------------------------
_checked = False


def collect(paths) -> list[Path]:
    out = []
    for s in paths:
        s = str(s).strip().strip('"')
        if not s:
            continue
        p = Path(s).expanduser()
        if p.is_dir():
            out += sorted(q for q in p.rglob("*") if q.suffix.lower() in (".md", ".markdown", ".mdown", ".mkd"))
        elif p.is_file():
            out.append(p)
        else:
            log(f"[!] пропущено (нет такого пути): {s}")
    seen, uniq = set(), []
    for p in out:
        k = str(p.resolve()).lower()
        if k not in seen:
            seen.add(k); uniq.append(p)
    return uniq


def convert(files: list[Path], o: Opt, cancel: threading.Event | None = None, prog=None) -> list[Path]:
    global _checked
    if not files:
        log("[!] нет входных файлов"); return []
    if not _checked:
        autofix(verbose=False)
        install_deps(engine_too=not any(engine_ok(e) for e in ORDER))
        _checked = True
    autofix()
    engines = pick(o.engine)
    log("[engine] порядок попыток: " + ", ".join(engines))
    jobs = []
    if o.merge:
        d = Path(o.out_dir) if o.out_dir else files[0].parent
        d.mkdir(parents=True, exist_ok=True)
        name = o.merge_name if o.merge_name.lower().endswith(".pdf") else o.merge_name + ".pdf"
        jobs.append((files, d / name))
    else:
        for f in files:
            d = Path(o.out_dir) if o.out_dir else f.parent
            d.mkdir(parents=True, exist_ok=True)
            jobs.append(([f], d / (f.stem + ".pdf")))
    done = []
    for i, (srcs, dst) in enumerate(jobs, 1):
        if cancel and cancel.is_set():
            log("[stop] отменено"); break
        if prog:
            prog(i - 1, len(jobs))
        if not o.overwrite:
            n = 1
            while dst.exists() and n < 1000:
                dst = dst.with_name(f"{dst.stem} ({n}).pdf"); n += 1
        label = srcs[0].name if len(srcs) == 1 else f"{len(srcs)} файлов"
        log(f"[{i}/{len(jobs)}] {label} → {dst.name}")
        t0, err = time.time(), None
        for en in engines:
            try:
                html = build_html(srcs, o, en)
                if os.environ.get("MD2PDF_DUMP_HTML"):
                    Path(str(dst) + ".html").write_text(html, "utf-8")
                part = dst.with_suffix(".pdf.part"); part.unlink(missing_ok=True)
                FUNCS[en](html, part, srcs[0].parent.resolve(), o)
                if not part.exists() or part.stat().st_size < 400:
                    raise EngineError("получен пустой PDF")
                dst.unlink(missing_ok=True); part.replace(dst)
                log(f"    ✔ {en}: {dst.stat().st_size/1024:.0f} КБ за {time.time()-t0:.1f} с")
                done.append(dst); err = None; break
            except Exception as e:
                err = e; log(f"    ✘ {en}: {e}")
                dst.with_suffix(".pdf.part").unlink(missing_ok=True)
        if err is not None:
            log(f"    !! не сконвертировано: {label}")
    if prog:
        prog(len(jobs), len(jobs))
    log(f"[готово] PDF создано: {len(done)}")
    return done


def open_path(p: Path):
    try:
        if IS_WIN:
            os.startfile(str(p))                                      # noqa
        else:
            subprocess.Popen(["open" if IS_MAC else "xdg-open", str(p)])
    except Exception as e:
        log(f"[open] {e}")


def diag_lines() -> list[str]:
    info = autofix()
    r = [f"{APP} {VER}", f"Python : {sys.version.split()[0]} ({BITS}-bit) {sys.executable}",
         f"ОС     : {platform.platform()}", f"venv   : {'да' if IN_VENV else 'нет'}", "", "Библиотеки:"]
    r += [f"  {'✔' if have(m) else ('✘' if req else '—')} {pip:<21}{d}" for m, (pip, d, req) in DEPS.items()]
    r += ["", "Движки:"] + [f"  {'✔' if engine_ok(e) else '✘'} {e}" for e in ORDER]
    r += ["", "Системное:", f"  GTK (Windows) : {info.get('gtk') or 'не найден'}",
          f"  WeasyPrint    : {info.get('weasyprint') or 'недоступен'}",
          f"  Chrome/Edge   : {info.get('browser') or 'не найден'}",
          f"  Playwright CR : {'готов' if playwright_ready() else 'браузер не установлен'}",
          "", f"Конфиг: {CFG}"]
    if have("weasyprint") and not engine_ok("weasyprint"):
        r += ["", "WeasyPrint установлен, но не импортируется → нет GTK/Pango:",
              "кнопки «Найти GTK» / «GTK → PATH» либо «Инструкции»."]
    if not any(engine_ok(e) for e in ORDER):
        r += ["", "Рабочих движков нет: «Установить библиотеки», «Playwright+Chromium»",
              "или установите Chrome/Edge (движок browser)."]
    return r


# ------------------------------- 7. инструкции ------------------------------------
HELP = f"""{APP} {VER} — инструкция и решение проблем

БЫСТРЫЙ СТАРТ: python md_to_pdf.py → «Диагностика» → «Проверить окружение» →
«Установить библиотеки» → «Файлы» → добавить .md → «Конвертировать».
Вручную: pip install markdown pymdown-extensions Pygments beautifulsoup4 weasyprint

ДВИЖКИ (порядок авто-перебора)
 weasyprint  лучшее качество печати: повтор шапки таблиц на каждой странице, нумерация
             страниц через CSS, закладки PDF. Нужны системные библиотеки GTK/Pango.
 playwright  свой Chromium: python -m playwright install chromium (кнопка в «Диагностике»).
 browser     уже установленный Chrome/Edge/Chromium в headless-режиме: ставить ничего
             не нужно, но колонтитулы недоступны.

СИСТЕМНЫЕ БИБЛИОТЕКИ ДЛЯ WEASYPRINT
 Windows: GTK3 Runtime {GTK_URL}
   (gtk3-runtime-*-win64.exe, отметить «Set up PATH»). Разрядность GTK должна совпадать
   с разрядностью Python (сейчас {BITS}-bit). Если PATH не прописался — кнопки «Найти GTK»
   и «GTK → PATH»; скрипт понимает также WEASYPRINT_DLL_DIRECTORIES и add_dll_directory.
   MSYS2: pacman -S mingw-w64-x86_64-pango mingw-w64-x86_64-gdk-pixbuf2 (C:\\msys64\\mingw64\\bin).
 macOS:  brew install pango gdk-pixbuf libffi (на Apple Silicon скрипт сам перезапускается
   с DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib).
 Ubuntu/Debian: sudo apt install python3-tk libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b \\
   libgdk-pixbuf-2.0-0 libffi-dev fonts-dejavu
 Fedora: sudo dnf install pango gdk-pixbuf2 libffi | Arch: sudo pacman -S pango gdk-pixbuf2 libffi

ЧАСТЫЕ ПРОБЛЕМЫ
 1 «cannot load library 'gobject-2.0-0'»/«libpango-1.0-0.dll» → GTK нет или не в PATH:
   «Найти GTK», «GTK → PATH», затем перезапуск терминала.
 2 «dlopen() failed … cairo» → на macOS/Linux нет pango/gdk-pixbuf (команды выше).
 3 «TypeError: PDF.__init__() takes 1 positional argument…» → рассинхрон weasyprint/pydyf:
   кнопка «Починить WeasyPrint» = pip install -U weasyprint pydyf tinycss2 cssselect2.
 4 «Pango version too old» → обновить GTK3 Runtime или выбрать движок browser.
 5 «externally-managed-environment» → скрипт повторит с --user/--break-system-packages;
   чище: python3 -m venv ~/.venv/md2pdf && ~/.venv/md2pdf/bin/pip install …
 6 Нет tkinter → apt install python3-tk / brew install python-tk / переустановить Python
   с компонентом «tcl/tk and IDLE»; пока его нет, работает CLI.
 7 Кириллица квадратиками → выбрать установленный шрифт (DejaVu Sans, Segoe UI, PT Sans),
   Linux: apt install fonts-dejavu; для CJK — Noto Sans CJK. Эмодзи WeasyPrint даёт монохромно.
 8 Картинки не видны → держите их рядом с .md; опция «Встраивать картинки (base64)» решает
   это для всех движков; внешние http-картинки без сети → включите «Офлайн».
 9 Широкая таблица за полями → «Автоуменьшение широких таблиц» (вкл.), «Альбомная»,
   кегль таблиц 7–8 pt, меньше поля. Длинные пути/хеши скрипт сам делит мягкими переносами.
10 Шапка таблицы не повторяется на новой странице → это умеет WeasyPrint (thead как
   table-header-group); в Markdown-таблице шапка — первая строка перед |---|.
11 Headless-браузер не создаёт PDF → закройте зависшие процессы браузера (скрипт уже
   использует отдельный --user-data-dir и --no-sandbox под root).
12 Отладка вёрстки: MD2PDF_DUMP_HTML=1 сохранит рядом с PDF промежуточный .html —
   его можно открыть в браузере и посмотреть, что реально печаталось.
13 Движки дают слегка разный результат (печатная модель CSS против браузерной) —
   один документ печатайте одним движком.

РАЗМЕТКА: таблицы Markdown и HTML (colspan/rowspan, inline-стили), сырой HTML (details, div,
span, table…), код с подсветкой, сноски, списки задач, ~~зачёркивание~~, !!! note, attr_list,
оглавление, YAML front matter (title/lang), Markdown внутри HTML при <div markdown="1">,
принудительный разрыв страницы строкой «<!-- pagebreak -->».

CLI: python md_to_pdf.py doc.md papka -o out --engine weasyprint --page-size A4 --landscape
     python md_to_pdf.py *.md --merge --merge-name kniga.pdf --toc --margins 20,15,20,15
     python md_to_pdf.py --doctor | --install-deps | --fix-weasyprint | --help-full
"""

# ----------------------------------- 8. GUI ---------------------------------------
SPEC = {  # (поле, подпись, тип, параметр) — весь интерфейс строится из этой таблицы
    "Вывод": [("out_dir", "Папка (пусто = рядом с .md)", "dir", 34),
              ("engine", "Движок", "combo", ENGINES),
              ("merge", "Объединить всё в один PDF", "check", None),
              ("merge_name", "Имя объединённого файла", "entry", 24),
              ("overwrite", "Перезаписывать существующие", "check", None),
              ("open_after", "Открыть PDF после конвертации", "check", None)],
    "Страница": [("page_size", "Формат", "combo", SIZES), ("landscape", "Альбомная", "check", None),
                 ("m_top", "Поле сверху, мм", "spin", (0, 60, 1)), ("m_right", "справа, мм", "spin", (0, 60, 1)),
                 ("m_bottom", "снизу, мм", "spin", (0, 60, 1)), ("m_left", "слева, мм", "spin", (0, 60, 1)),
                 ("page_numbers", "Нумерация страниц", "check", None),
                 ("header_text", "Верхний колонтитул", "entry", 24)],
    "Текст": [("font", "Шрифт текста", "combo_e", FONTS), ("mono", "Шрифт кода", "combo_e", MONOS),
              ("font_size", "Кегль текста, pt", "spin", (6, 24, 0.5)),
              ("line_height", "Межстрочный", "spin", (1.0, 2.5, 0.05)),
              ("code_size", "Кегль кода, pt", "spin", (5, 18, 0.5)),
              ("table_size", "Кегль таблиц, pt", "spin", (5, 18, 0.5)),
              ("code_style", "Стиль подсветки", "combo", STYLES),
              ("zebra", "Полосатые таблицы", "check", None),
              ("table_shrink", "Автоуменьшение широких таблиц", "check", None)],
    "Структура и разметка": [("toc", "Добавить оглавление", "check", None),
                             ("toc_title", "Заголовок оглавления", "entry", 22),
                             ("h1_break", "Каждый H1 с новой страницы", "check", None),
                             ("smarty", "Умная типографика", "check", None),
                             ("tasklist", "Списки задач - [x]", "check", None),
                             ("strike", "Зачёркивание ~~текст~~", "check", None),
                             ("admonition", "Блоки !!! note", "check", None),
                             ("nl2br", "Перевод строки = <br>", "check", None),
                             ("front_matter", "Обрабатывать YAML front matter", "check", None)],
    "Ресурсы": [("embed_images", "Встраивать картинки в PDF (base64)", "check", None),
                ("offline", "Офлайн: не грузить внешние ресурсы", "check", None),
                ("css_file", "Свой CSS-файл", "file", 44)],
}


def run_gui() -> int:
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox, scrolledtext
    except Exception as e:
        print(f"tkinter недоступен: {e}\nCLI: python {Path(__file__).name} file.md -o out\n"
              "Как поставить tkinter — пункт 6 в «python md_to_pdf.py --help-full»")
        return 2
    o = Opt.load()
    root = tk.Tk(); root.title(f"{APP} {VER}"); root.geometry("960x780"); root.minsize(840, 620)
    if IS_WIN:
        try:
            import ctypes; ctypes.windll.shcore.SetProcessDpiAwareness(1)
            root.call("tk", "scaling", max(1.0, root.winfo_fpixels("1i") / 72.0))
        except Exception:
            pass
    stl = ttk.Style()
    for t in ("vista", "clam", "aqua", "default"):
        if t in stl.theme_names():
            stl.theme_use(t); break
    q: "queue.Queue[str]" = queue.Queue()
    global _sink
    _sink = q.put
    cancel, worker = threading.Event(), [None]
    V = {k: (tk.BooleanVar(value=v) if isinstance(v, bool) else tk.DoubleVar(value=v)
             if isinstance(v, float) else tk.StringVar(value=v)) for k, v in asdict(o).items()}

    def opts() -> Opt:
        cur = Opt()
        for k in asdict(cur):
            try:
                setattr(cur, k, css_box.get("1.0", "end").strip() if k == "extra_css" else V[k].get())
            except Exception:
                pass
        return cur

    def bg(fn):
        threading.Thread(target=fn, daemon=True).start()

    nb = ttk.Notebook(root); nb.pack(fill="both", expand=True, padx=8, pady=(8, 0))
    t_files, t_look, t_md, t_diag = (ttk.Frame(nb) for _ in range(4))
    for f, n in ((t_files, "Файлы"), (t_look, "Оформление"), (t_md, "Разметка / CSS"), (t_diag, "Диагностика")):
        nb.add(f, text=f"  {n}  ")

    def group(parent, name):
        g = ttk.LabelFrame(parent, text=name)
        for r, (key, lab, kind, arg) in enumerate(SPEC[name]):
            if kind == "check":
                ttk.Checkbutton(g, text=lab, variable=V[key]).grid(row=r, column=0, columnspan=2,
                                                                   sticky="w", padx=6, pady=2)
                continue
            ttk.Label(g, text=lab).grid(row=r, column=0, sticky="w", padx=6, pady=2)
            if kind == "combo":
                w = ttk.Combobox(g, textvariable=V[key], state="readonly", width=18, values=arg)
            elif kind == "combo_e":
                w = ttk.Combobox(g, textvariable=V[key], values=arg, width=42)
            elif kind == "spin":
                w = ttk.Spinbox(g, from_=arg[0], to=arg[1], increment=arg[2], textvariable=V[key], width=8)
            elif kind in ("file", "dir"):
                w = ttk.Frame(g); ttk.Entry(w, textvariable=V[key], width=arg).pack(side="left")
                ttk.Button(w, text="…", width=3, command=lambda k=key, t=kind: V[k].set(
                    (filedialog.askdirectory() if t == "dir" else
                     filedialog.askopenfilename(filetypes=[("CSS", "*.css"), ("Все", "*.*")])) or V[k].get())
                ).pack(side="left", padx=3)
            else:
                w = ttk.Entry(g, textvariable=V[key], width=arg)
            w.grid(row=r, column=1, sticky="w", padx=6, pady=2)
        return g

    # --- вкладка «Файлы»: список путей (можно править руками и менять порядок строк) ---
    lf = ttk.Frame(t_files); lf.pack(side="left", fill="both", expand=True, padx=8, pady=8)
    ttk.Label(lf, text="Пути к .md или к папкам — по одному в строке (порядок = порядок в объединённом PDF):"
              ).pack(anchor="w")
    flist = scrolledtext.ScrolledText(lf, height=14, font=("Consolas", 9), wrap="none")
    flist.pack(fill="both", expand=True, pady=4)

    def add(paths):
        cur = [x for x in flist.get("1.0", "end").splitlines() if x.strip()]
        for p in paths:
            if p and str(p) not in cur:
                cur.append(str(p))
        flist.delete("1.0", "end"); flist.insert("1.0", "\n".join(cur) + "\n")

    bar = ttk.Frame(lf); bar.pack(fill="x")
    ttk.Button(bar, text="Добавить файлы…", width=18, command=lambda: add(filedialog.askopenfilenames(
        filetypes=[("Markdown", "*.md *.markdown *.mdown *.mkd"), ("Все", "*.*")]))).pack(side="left", padx=2)
    ttk.Button(bar, text="Добавить папку…", width=18,
               command=lambda: add([filedialog.askdirectory()])).pack(side="left", padx=2)
    ttk.Button(bar, text="Очистить", width=12,
               command=lambda: flist.delete("1.0", "end")).pack(side="left", padx=2)
    group(t_files, "Вывод").pack(side="right", fill="y", padx=8, pady=8)

    group(t_look, "Страница").pack(side="left", fill="both", expand=True, padx=8, pady=8)
    group(t_look, "Текст").pack(side="right", fill="both", expand=True, padx=8, pady=8)
    group(t_md, "Структура и разметка").pack(side="left", fill="y", padx=8, pady=8)
    rp = ttk.Frame(t_md); rp.pack(side="right", fill="both", expand=True, padx=8, pady=8)
    group(rp, "Ресурсы").pack(fill="x")
    cf = ttk.LabelFrame(rp, text="Дополнительный CSS (применяется последним)")
    cf.pack(fill="both", expand=True, pady=8)
    css_box = scrolledtext.ScrolledText(cf, height=8, font=("Consolas", 10), wrap="none")
    css_box.pack(fill="both", expand=True, padx=6, pady=6); css_box.insert("1.0", o.extra_css)

    # --- диагностика ---
    dtxt = scrolledtext.ScrolledText(t_diag, height=16, font=("Consolas", 10), wrap="word")
    dtxt.pack(fill="both", expand=True, padx=8, pady=8)

    def doctor():
        dtxt.configure(state="normal"); dtxt.delete("1.0", "end")
        dtxt.insert("1.0", "\n".join(diag_lines())); dtxt.configure(state="disabled")
        log("[doctor] проверка завершена")

    def gtk_find():
        d = find_gtk()
        if d:
            apply_gtk(d); messagebox.showinfo(APP, f"GTK найден и подключён:\n{d}")
        elif messagebox.askyesno(APP, "GTK3 Runtime не найден.\nОткрыть страницу загрузки?"):
            webbrowser.open(GTK_URL)
        doctor()

    def gtk_path():
        d = find_gtk()
        if not d:
            messagebox.showwarning(APP, "Сначала установите GTK3 Runtime."); return
        messagebox.showinfo(APP, f"{d}\nдобавлен в PATH пользователя." if persist_path(d)
                            else "Не удалось изменить PATH (см. журнал).")

    def show_help():
        w = tk.Toplevel(root); w.title("Инструкции и решение проблем"); w.geometry("900x700")
        t = scrolledtext.ScrolledText(w, wrap="word", font=("Consolas", 10))
        t.pack(fill="both", expand=True); t.insert("1.0", HELP); t.configure(state="disabled")

        def save():
            p = filedialog.asksaveasfilename(defaultextension=".txt", initialfile="md2pdf_README.txt")
            if p:
                Path(p).write_text(HELP, "utf-8"); log(f"[help] сохранено: {p}")
        ttk.Button(w, text="Сохранить в файл…", command=save).pack(pady=6)

    db = ttk.Frame(t_diag); db.pack(fill="x", padx=8, pady=(0, 8))
    for txt, cmd in (("Проверить окружение", lambda: bg(doctor)),
                     ("Установить библиотеки", lambda: bg(lambda: (install_deps(), doctor()))),
                     ("Починить WeasyPrint", lambda: bg(lambda: (fix_weasyprint(), doctor()))),
                     ("Найти GTK", gtk_find), ("GTK → PATH", gtk_path),
                     ("Playwright+Chromium", lambda: bg(lambda: (install_playwright(), doctor()))),
                     ("Инструкции", show_help)):
        ttk.Button(db, text=txt, command=cmd).pack(side="left", padx=3)

    # --- журнал и кнопки ---
    bt = ttk.Frame(root); bt.pack(fill="x", padx=8, pady=8)
    ttk.Label(bt, text="Журнал:").pack(anchor="w")
    lg = scrolledtext.ScrolledText(bt, height=10, font=("Consolas", 9), wrap="word"); lg.pack(fill="both")
    pb = ttk.Progressbar(bt); pb.pack(fill="x", pady=(6, 4))
    act = ttk.Frame(bt); act.pack(fill="x")
    go = ttk.Button(act, text="Конвертировать", width=20)
    stop = ttk.Button(act, text="Стоп", width=10, state="disabled")
    go.pack(side="left"); stop.pack(side="left", padx=6)
    ttk.Button(act, text="Сохранить настройки",
               command=lambda: (opts().save(), log(f"[cfg] сохранено: {CFG}"))).pack(side="right")
    ttk.Button(act, text="Очистить журнал", command=lambda: lg.delete("1.0", "end")).pack(side="right", padx=6)

    def pump():
        try:
            while True:
                lg.insert("end", q.get_nowait() + "\n"); lg.see("end")
        except queue.Empty:
            pass
        root.after(120, pump)

    def start():
        if worker[0] and worker[0].is_alive():
            return
        files = collect(flist.get("1.0", "end").splitlines())
        if not files:
            messagebox.showwarning(APP, "Добавьте хотя бы один .md файл."); return
        cur = opts(); cur.save(); cancel.clear()
        go.configure(state="disabled"); stop.configure(state="normal")

        def job():
            try:
                res = convert(files, cur, cancel, lambda d, t: pb.configure(maximum=max(t, 1), value=d))
                if res and cur.open_after:
                    open_path(res[0])
            except Exception:
                log(traceback.format_exc())
            finally:
                root.after(0, lambda: (go.configure(state="normal"), stop.configure(state="disabled")))
        worker[0] = threading.Thread(target=job, daemon=True); worker[0].start()

    go.configure(command=start)
    stop.configure(command=lambda: (cancel.set(), log("[stop] остановлюсь после текущего файла…")))
    log(f"{APP} {VER} — готов. Вкладка «Диагностика» → «Проверить окружение».")
    pump(); bg(doctor)
    root.mainloop()
    return 0


# ----------------------------------- 9. CLI ---------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="md_to_pdf.py",
                                 description=f"{APP} {VER}: Markdown(+HTML) → PDF. Без аргументов — GUI.")
    ap.add_argument("inputs", nargs="*", help=".md файлы и/или папки (рекурсивно)")
    ap.add_argument("-o", "--out-dir", default=""); ap.add_argument("--engine", choices=ENGINES)
    ap.add_argument("--merge", action="store_true"); ap.add_argument("--merge-name")
    ap.add_argument("--page-size", choices=SIZES); ap.add_argument("--landscape", action="store_true")
    ap.add_argument("--margins", metavar="T,R,B,L", help="поля в мм, например 20,15,20,15")
    ap.add_argument("--font-size", type=float); ap.add_argument("--table-font-size", type=float)
    ap.add_argument("--css"); ap.add_argument("--toc", action="store_true")
    ap.add_argument("--no-embed-images", action="store_true"); ap.add_argument("--offline", action="store_true")
    ap.add_argument("--gui", action="store_true"); ap.add_argument("--doctor", action="store_true")
    ap.add_argument("--install-deps", action="store_true"); ap.add_argument("--fix-weasyprint", action="store_true")
    ap.add_argument("--help-full", action="store_true", help="полная инструкция и решение проблем")
    a = ap.parse_args(argv)
    if a.help_full:
        print(HELP); return 0
    if a.install_deps:
        install_deps(); autofix(); return 0
    if a.fix_weasyprint:
        fix_weasyprint(); ok, v = probe_weasyprint()
        print("WeasyPrint:", v if ok else f"всё ещё не работает: {v}"); return 0 if ok else 1
    if a.doctor:
        print("\n".join(diag_lines())); return 0
    if a.gui or not a.inputs:
        return run_gui()
    o = Opt.load()
    for src, dst in (("engine", "engine"), ("out_dir", "out_dir"), ("merge_name", "merge_name"),
                     ("page_size", "page_size"), ("font_size", "font_size"),
                     ("table_font_size", "table_size"), ("css", "css_file")):
        v = getattr(a, src, None)
        if v:
            setattr(o, dst, v)
    o.merge, o.landscape = o.merge or a.merge, o.landscape or a.landscape
    o.toc, o.offline = o.toc or a.toc, o.offline or a.offline
    if a.no_embed_images:
        o.embed_images = False
    if a.margins:
        try:
            o.m_top, o.m_right, o.m_bottom, o.m_left = [float(x) for x in a.margins.split(",")]
        except Exception:
            print("--margins: нужно T,R,B,L в мм"); return 2
    fs = collect(a.inputs)
    if not fs:
        print("Не найдено .md файлов"); return 1
    return 0 if convert(fs, o) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
