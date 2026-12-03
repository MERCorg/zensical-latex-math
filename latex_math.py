import hashlib
import html
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from re import Match, Pattern
from typing import Any

from markdown import Extension
from markdown.postprocessors import Postprocessor
from markdown.preprocessors import Preprocessor

try:
    from zensical.extensions.context import ContextPreprocessor as _ContextPreprocessor

    _HAS_ZENSICAL = True
except ImportError:
    _HAS_ZENSICAL = False


logger = logging.getLogger("mkdocs.plugins.latex_math")


@dataclass
class LatexMathConfig:
    latex_path: str = "latex"
    dvisvgm_path: str = "dvisvgm"
    # Rendered SVGs, kept across runs. Relative paths are taken from the
    # project root. It must not be inside the site directory: zensical
    # deletes that whenever a build or serve starts, also while another
    # zensical process is rendering into it.
    cache_dir: str = ".latex-math-cache"
    # Snippets of one page rendered at the same time; 0 means one per CPU.
    jobs: int = 0


def _hash(tex: str) -> str:
    h = hashlib.sha1()
    h.update(b"latex-math")
    h.update(tex.encode("utf-8"))
    return h.hexdigest()


_SVG_ID_DEF_RE = re.compile(r"""\bid=(['"])(?P<id>[^'"]+)\1""")
_SVG_ID_REF_RE = re.compile(r"""\b(xlink:href|href)=(['"])#(?P<id>[^'"]+)\2""")

# See the README.md
_MATH_FONT_PT = 14.0

# Line width that wrapping content (e.g. algorithms) is typeset at, roughly
# the width of the page's content column at the base font size.
_TEXT_WIDTH_PT = 600

_SVG_DIM_RE = re.compile(r"""\b(width|height)=(['"])([\d.]+)pt\2""")


def _svg_dims_to_em(svg_markup: str, reference_pt: float = _MATH_FONT_PT) -> str:
    """Rewrite the outer <svg>'s pt-based width/height to em, relative to
    `reference_pt` (see _MATH_FONT_PT above), so the rendered math scales
    with the surrounding text's font-size rather than a fixed pixel size."""

    def repl(m: Match[str]) -> str:
        attr, quote, value = m.group(1), m.group(2), float(m.group(3))
        return f"{attr}={quote}{value / reference_pt:.4f}em{quote}"

    # Only the outer <svg> tag has pt-based width/height attributes.
    return _SVG_DIM_RE.sub(repl, svg_markup, count=2)


def _namespace_svg_ids(svg_markup: str, prefix: str) -> str:
    """Prefix every id (and the hrefs pointing at it) in a dvisvgm-generated
    SVG with a hash unique to this snippet's source.

    dvisvgm names glyph paths after nothing more than the font slot and
    character code (e.g. `g0-102`), which is only unique within a single
    dvisvgm invocation. Every snippet on a page is rendered by a separate
    invocation and then inlined as raw SVG into the same HTML document, so
    two snippets that use different fonts can easily assign that same id to two
    different glyph outlines.
    """
    svg_markup = _SVG_ID_DEF_RE.sub(rf"id=\g<1>{prefix}-\g<id>\g<1>", svg_markup)
    svg_markup = _SVG_ID_REF_RE.sub(rf"\g<1>=\g<2>#{prefix}-\g<id>\g<2>", svg_markup)
    return svg_markup


_TEX_TEMPLATE = r"""\documentclass{article}
\usepackage{amsmath,amssymb}
\setlength{\textwidth}{%spt}
\usepackage[active,tightpage,align=middle]{preview}
%s
\begin{document}
\fontsize{%spt}{%spt}\selectfont

\begin{preview}
%s
\end{preview}
\end{document}
    """

# Part of every cache key: bump it when the latex or dvisvgm invocation, or
# the post-processing of their SVG, changes, so that cached SVGs are not
# reused.
_CACHE_VERSION = 1

# SVGs this process has rendered or read, by cache key.
_memo: dict[str, str] = {}
_memo_lock = threading.Lock()


def _render_to_svg(
    tex_body: str,
    pdflatex_preamble: str,
    cache_dir: str,
    latex_path: str,
    dvisvgm_path: str,
) -> str:
    """Return the em-scaled SVG of `tex_body`, rendering it only when no
    render (in this process, an earlier one or a concurrent one) has already
    put it in `cache_dir`."""
    tex = _TEX_TEMPLATE % (
        _TEXT_WIDTH_PT,
        pdflatex_preamble,
        _MATH_FONT_PT,
        _MATH_FONT_PT,
        tex_body,
    )
    # Keyed on the whole document, so a different preamble, font size or text
    # width gives a different entry. The cache trusts the hash: an entry is
    # not checked against its key, as in other content-addressed caches.
    # SHA-256 makes accidental collisions negligible and crafted ones
    # infeasible.
    key = hashlib.sha256(f"{_CACHE_VERSION}\0{tex}".encode("utf-8")).hexdigest()
    basename = "latex-" + key

    with _memo_lock:
        if basename in _memo:
            return _memo[basename]

    # The disk cache only saves time; the result never depends on it. A file
    # in it is complete (it is published with a single rename) and is never
    # rewritten, so whatever is read is correct, and any failure to read or
    # publish it falls back to rendering, or to not caching, instead of to an
    # error. Such failures happen on Windows: a file that another process has
    # just renamed into place, or that a virus scanner is inspecting, briefly
    # cannot be opened.
    svg_path = os.path.join(cache_dir, basename + ".svg")
    try:
        with open(svg_path, encoding="utf-8") as f:
            svg_markup = f.read()
    except OSError:
        # Each render works in a directory of its own, so two processes that
        # render the same snippet (`zensical build` next to a running
        # `zensical serve`) never touch each other's .tex and .dvi files.
        build_dir = tempfile.mkdtemp(prefix=basename + "-", dir=cache_dir)
        try:
            svg_markup = _run_latex_dvisvgm(
                tex, basename, build_dir, latex_path, dvisvgm_path
            )
            # os.rename does not replace an existing file on Windows, so a
            # published SVG is never rewritten while a reader has it open; if
            # another process published the same SVG first, keep that one.
            # (On POSIX the rename replaces the file atomically, which readers
            # do not notice.)
            try:
                os.rename(os.path.join(build_dir, basename + ".svg"), svg_path)
            except OSError:
                pass
        finally:
            shutil.rmtree(build_dir, ignore_errors=True)

    with _memo_lock:
        _memo[basename] = svg_markup
    return svg_markup


def _run_latex_dvisvgm(
    tex: str,
    basename: str,
    build_dir: str,
    latex_path: str,
    dvisvgm_path: str,
) -> str:
    """Typeset the document `tex` in the private directory `build_dir` and
    leave the em-scaled SVG there as `<basename>.svg`; returns its markup."""
    svg_path = os.path.join(build_dir, basename + ".svg")

    tex_file = os.path.join(build_dir, basename + ".tex")
    with open(tex_file, "w", encoding="utf-8") as f:
        f.write(tex)

    proc = subprocess.run(
        [
            latex_path,
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-output-directory",
            build_dir,
            tex_file,
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"latex failed with code {proc.returncode}\n{proc.stdout.decode('utf-8')}"
        )

    dvi_file = os.path.join(build_dir, basename + ".dvi")
    proc = subprocess.run(
        [dvisvgm_path, "--no-fonts", "--currentcolor", dvi_file, "-o", svg_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"dvisvgm failed with code {proc.returncode}\n{proc.stdout.decode('utf-8')}"
        )

    with open(svg_path, encoding="utf-8") as f:
        svg_markup = f.read()
    svg_markup = _svg_dims_to_em(svg_markup)
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(svg_markup)
    return svg_markup


def _is_build_command() -> bool:
    """True when this process was launched via `zensical build` rather than
    `zensical serve`.

    Zensical runs as a single long-lived embedded Python interpreter for the
    whole process, so the CLI subcommand chosen at start-up (`sys.argv[1]`)
    reliably tells us which lifecycle we're in: `build` should fail hard on
    bad LaTeX/syntax so CI/publishing catches it, while `serve`'s live-reload
    loop should keep running and show the error inline instead.
    """
    return len(sys.argv) > 1 and sys.argv[1] == "build"


def _render_error_html(tex_body: str, error: Exception) -> str:
    """Render a visible error block instead of raising, so a bad LaTeX/syntax
    snippet turns into an in-page error rather than aborting the whole build
    (which would otherwise kill `zensical serve`)."""
    message = html.escape(str(error)).replace("\n", "<br>")
    source = html.escape(tex_body)
    return (
        '<pre style="color:#b00020; background:#fdecea; border:1px solid #b00020; '
        "border-radius:4px; padding:0.75em; white-space:pre-wrap; "
        'font-size:0.85em;"><strong>LaTeX render error:</strong> '
        f"{message}\n\n{source}</pre>"
    )


def _extract_math_preamble(text: str) -> tuple[str, str]:
    fence_re = re.compile(
        r"(^|\n)(?P<fence>```|~~~)\s*(?P<info>math_preamble*\b[^\n]*)\n(?P<body>.*?)(?P=fence)[ \t]*(?:\n|$)",
        re.DOTALL,
    )
    m = fence_re.search(text)
    if not m:
        return text, ""
    body = m.group("body").rstrip()
    start, end = m.span()
    return text[:start] + text[end:], body


_INFO_TAG_RE = re.compile(r"^[a-zA-Z0-9-]+$")


def _extra_classes(info: str) -> list[str]:
    """`info` is the fenced block's info string, e.g. `math algorithm` for a
    ```math algorithm``` block. Any tags after the leading `math` become
    `latex-math-block--<tag>` modifier classes (see extra.css) on the
    rendered block's wrapper `<div>` — a hint the page author gives in the
    markdown itself, not something the plugin infers from the LaTeX body, so
    it doesn't depend on guessing which environments/macros mean what.
    Tags that aren't a plain word (so couldn't safely become a CSS class /
    HTML attribute value) are silently dropped.
    """
    tags = info.split()[1:]
    return [f"latex-math-block--{tag}" for tag in tags if _INFO_TAG_RE.match(tag)]


_FENCED_MATH_RE: Pattern[str] = re.compile(
    r"(^|\n)(?P<fence>```|~~~)\s*(?P<info>math\b[^\n]*)\n(?P<body>.*?)(?P=fence)[ \t]*(?:\n|$)",
    re.DOTALL,
)

# Math is often wrapped across source lines by an editor/formatter, so a
# single $...$ pair may span several lines. Uses negative lookaheads to
# prevent matching across blank lines or unrelated dollar signs.
_INLINE_MATH_RE: Pattern[str] = re.compile(r"\$((?:(?!\$)(?!\n[ \t]*\n)[\s\S])+?)\$")


def _prerender(
    md_text: str,
    pdflatex_preamble: str,
    cache_dir: str,
    latex_path: str,
    dvisvgm_path: str,
    jobs: int,
) -> None:
    """Render every snippet of a page in parallel, so that the replacement
    passes below find them in the memo.

    Zensical hands pages to the extension one at a time, and a cold render
    is one latex and one dvisvgm process, about two seconds on Windows, so
    rendering a page's snippets one after the other dominates a build.
    The subprocesses run outside the GIL, so threads are enough. This is
    only an optimisation: a snippet it misses or fails on is rendered (and
    its error reported) by the replacement passes as before.
    """
    bodies = [m.group("body").rstrip() for m in _FENCED_MATH_RE.finditer(md_text)]
    rest = _FENCED_MATH_RE.sub("\n", md_text)
    bodies += [f"${m.group(1).strip()}$" for m in _INLINE_MATH_RE.finditer(rest)]

    def render(body: str) -> None:
        try:
            _render_to_svg(body, pdflatex_preamble, cache_dir, latex_path, dvisvgm_path)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        list(pool.map(render, dict.fromkeys(bodies)))


def _replace_fenced_math(
    md_text: str,
    pdflatex_preamble: str,
    cache_dir: str,
    latex_path: str,
    dvisvgm_path: str,
) -> str:
    fence_re = _FENCED_MATH_RE

    def repl(m: Match[str]) -> str:
        body = m.group("body").rstrip()
        extra_classes = _extra_classes(m.group("info"))
        h = _hash(body)
        try:
            svg_markup = _render_to_svg(
                body,
                pdflatex_preamble,
                cache_dir,
                latex_path,
                dvisvgm_path,
            )
            svg_markup = _namespace_svg_ids(svg_markup, h)
        except Exception as exc:
            logger.error("Failed to render LaTeX math block:\n%s\n%s", body, exc)
            if _is_build_command():
                raise
            return f"\n{_render_error_html(body, exc)}\n"
        # svg_markup's width/height are already in em (see _svg_dims_to_em),
        # so it renders at the same font-size as the surrounding text; the
        # wrapper (see extra.css) only needs to align it and allow
        # horizontal scrolling for blocks too wide for the viewport.
        classes = " ".join(["latex-math-block", *extra_classes])
        return f'\n<div class="{classes}">\n{svg_markup}\n</div>\n\n'

    return fence_re.sub(repl, md_text)


_SVG_VIEWBOX_RE = re.compile(
    r"""\bviewBox=(['"])\s*[-\d.]+\s+(?P<min_y>-?[\d.]+)\s+[-\d.]+\s+(?P<height>[\d.]+)\s*\1"""
)


def _svg_baseline_offset(svg_markup: str) -> float:
    """Depth (in pt) that a dvisvgm SVG extends below its own baseline.

    dvisvgm places the DVI baseline at local y=0, with the viewBox's min-y
    equal to minus the ascent. So min_y + height is how far the glyph's
    lowest point sits below that baseline (descenders) — 0 when nothing
    hangs below it. Used to replace `vertical-align: middle` (which
    aligns the box's vertical center to the x-height midline, not the
    baseline) with the offset that actually lines the rendered TeX up
    with the surrounding text's baseline.
    """
    m = _SVG_VIEWBOX_RE.search(svg_markup)
    if not m:
        return 0.0
    return float(m.group("min_y")) + float(m.group("height"))


def _replace_display_math(
    md_text: str,
    pdflatex_preamble: str,
    cache_dir: str,
    latex_path: str,
    dvisvgm_path: str,
    placeholders: dict[str, str],
) -> str:
    disp_re = _INLINE_MATH_RE

    def repl(m: Match[str]) -> str:
        body = f"${m.group(1).strip()}$"
        h = _hash(body)
        try:
            svg_markup = _render_to_svg(
                body,
                pdflatex_preamble,
                cache_dir,
                latex_path,
                dvisvgm_path,
            )
            svg_markup = _namespace_svg_ids(svg_markup, h)
            descent = _svg_baseline_offset(svg_markup)
            svg_markup = re.sub(r"<\?xml[^?]*\?>", "", svg_markup).strip()
            svg_markup = svg_markup.replace("\n", "")
            span_html = (
                f'<span style="display: inline-block; vertical-align: {-descent:.3f}pt;">'
                f"{svg_markup}</span>"
            )
        except Exception as exc:
            logger.error("Failed to render inline LaTeX math %r: %s", body, exc)
            if _is_build_command():
                raise
            span_html = _render_error_html(body, exc)
        placeholder = f"LATEXSVGINLINE{h}"
        placeholders[placeholder] = span_html
        return placeholder

    return disp_re.sub(repl, md_text)


# ----------------------------------------------------------------------------
# Processors
# ----------------------------------------------------------------------------


class LatexMathPreprocessor(Preprocessor):
    """Render fenced math blocks and replace inline $...$ with placeholders."""

    name = "latex_math"

    def __init__(self, md: Any, config: LatexMathConfig) -> None:
        super().__init__(md)
        self.config = config

    def _cache_dir(self) -> str:
        root_dir = "."
        if _HAS_ZENSICAL:
            context = _ContextPreprocessor.from_markdown(self.md)  # type: ignore
            if context:
                root_dir = context.config.get("root_dir", ".")
        return os.path.join(root_dir, self.config.cache_dir)

    def run(self, lines: list[str]) -> list[str]:
        text = "\n".join(lines)

        # Per-page placeholder map, read by LatexMathPostprocessor.
        placeholders: dict[str, str] = {}
        self.md._latex_svg_placeholders = placeholders  # type: ignore

        try:
            cache_dir = self._cache_dir()
            os.makedirs(cache_dir, exist_ok=True)

            text, preamble = _extract_math_preamble(text)
            _prerender(
                text,
                preamble,
                cache_dir,
                self.config.latex_path,
                self.config.dvisvgm_path,
                self.config.jobs or os.cpu_count() or 1,
            )
            text = _replace_fenced_math(
                text,
                preamble,
                cache_dir,
                self.config.latex_path,
                self.config.dvisvgm_path,
            )
            text = _replace_display_math(
                text,
                preamble,
                cache_dir,
                self.config.latex_path,
                self.config.dvisvgm_path,
                placeholders,
            )
        except Exception:
            # Per-snippet latex/dvisvgm failures are already handled above
            # (and re-raised here to fail `build` hard when relevant); this
            # catches anything else unexpected. During `serve`, that must
            # not take down the dev server for every other page, so log it
            # and fall back to the untouched source for this page. During
            # `build`, surface it as a hard failure like the per-snippet
            # errors above.
            logger.exception(
                "latex_math preprocessor failed; leaving page source untouched"
            )
            if _is_build_command():
                raise
            return lines

        return text.split("\n")


class LatexMathPostprocessor(Postprocessor):
    """Substitute inline-math placeholders with their SVG <span> HTML."""

    name = "latex_math"

    def run(self, text: str) -> str:
        for placeholder, span_html in getattr(
            self.md, "_latex_svg_placeholders", {}
        ).items():
            text = text.replace(placeholder, span_html)
        return text


class LatexMathExtension(Extension):
    """Render LaTeX math as inline SVG via latex + dvisvgm."""

    name = "latex_math"

    def __init__(self, **kwargs: Any) -> None:
        self._kwargs = kwargs

    def extendMarkdown(self, md: Any) -> None:
        md.registerExtension(self)
        config = LatexMathConfig(**self._kwargs)

        preprocessor = LatexMathPreprocessor(md, config)
        # Priority 30: before superfences' fenced_code_block (25) so we claim
        # ```math blocks before superfences can treat them as code.
        md.preprocessors.register(preprocessor, preprocessor.name, 30)

        postprocessor = LatexMathPostprocessor(md)
        # Priority 25: after raw_html (30) restores stashed HTML blocks.
        md.postprocessors.register(postprocessor, postprocessor.name, 25)


def makeExtension(**kwargs: Any) -> LatexMathExtension:
    return LatexMathExtension(**kwargs)
