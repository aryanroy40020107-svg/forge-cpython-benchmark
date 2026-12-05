#!/usr/bin/env python3
"""
Atlas Forge: Declarative Fact & Rule-Based Multi-Version Architecture Indexer
- Extension-keyed comment & keyword inheritance (.c, .h, .cpp, .py, .rs, .go, .cu, etc.)
- Asymmetric 2-pass indexing: strips comments/strings for graph accuracy, re-links verified symbols in doc-comments
- Built-in GitHub & GitHub Pages size/file/time circuit breakers
"""
import html, json, os, re, shutil, subprocess, sys, time
from collections import defaultdict
from pathlib import Path

# Structural definition patterns (language-agnostic shape rules + C preprocessor fallback)
STRUCTURAL_DEF_RULES = [
    re.compile(r'^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]{2,})'),
    re.compile(r'^(?:[a-z_]+\s+){1,3}([A-Za-z_][A-Za-z0-9_]{2,})\s*(?:<[^>]+>)?\s*\{'),
    re.compile(r'^(?:[A-Za-z_][\w:<>\[\]\*&\s]*?\s+)?([A-Za-z_][A-Za-z0-9_]{2,})\s*(?:<[^>]+>)?\s*\([^;]*\)\s*(?:->\s*[^\{:]+)?[\{:]\s*$'),
    re.compile(r'^(?:[a-z_]+\s+)*([A-Z][A-Z0-9_]{2,}|[A-Za-z_][A-Za-z0-9_]{3,})\s*:?=\s*'),
]
TOKEN_RE = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]{2,})\b')

DEFAULT_LANG_RULES = {
    ".c": {
        "line_comment": "//",
        "block_comment": ["/*", "*/"],
        "ignore": [
            "int", "void", "char", "return", "const", "static", "struct", "enum", "union",
            "typedef", "extern", "inline", "sizeof", "if", "else", "for", "while", "do",
            "switch", "case", "break", "continue", "default", "goto", "unsigned", "signed",
            "long", "short", "float", "double", "bool", "true", "false", "NULL", "include",
            "define", "ifdef", "ifndef", "endif", "defined", "pragma"
        ]
    },
    ".h":   { "inherits": ".c" },
    ".cpp": { "inherits": ".c", "ignore": ["class", "public", "private", "protected", "virtual", "override", "template", "typename", "namespace", "using", "new", "delete", "nullptr", "auto", "constexpr", "noexcept", "this"] },
    ".cc":  { "inherits": ".cpp" },
    ".hpp": { "inherits": ".cpp" },
    ".cu":  { "inherits": ".cpp", "ignore": ["__global__", "__device__", "__host__", "__shared__", "blockIdx", "threadIdx", "blockDim", "gridDim"] },
    ".cuh": { "inherits": ".cu" },
    ".py": {
        "line_comment": "#",
        "ignore": [
            "def", "class", "return", "import", "from", "as", "if", "elif", "else", "for",
            "while", "break", "continue", "pass", "raise", "try", "except", "finally", "with",
            "in", "is", "not", "and", "or", "lambda", "yield", "async", "await", "None",
            "True", "False", "self", "cls", "global", "nonlocal"
        ]
    },
    ".rs": {
        "line_comment": "//",
        "block_comment": ["/*", "*/"],
        "ignore": [
            "fn", "let", "mut", "pub", "struct", "enum", "trait", "impl", "for", "in", "if",
            "else", "match", "loop", "while", "break", "continue", "return", "use", "mod",
            "crate", "self", "super", "where", "type", "const", "static", "unsafe", "async",
            "await", "true", "false", "Some", "None", "Ok", "Err"
        ]
    },
    ".go": {
        "line_comment": "//",
        "block_comment": ["/*", "*/"],
        "ignore": [
            "func", "var", "const", "type", "struct", "interface", "map", "chan", "package",
            "import", "return", "if", "else", "for", "range", "switch", "case", "default",
            "break", "continue", "go", "defer", "select", "nil", "true", "false", "make",
            "new", "len", "cap", "append", "error"
        ]
    }
}

def run_cmd(cmd, cwd=None):
    subprocess.run(cmd, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def resolve_ext_rule(ext, lang_rules, extra_ignore=None):
    merged_ignore = set(extra_ignore or [])
    line_com, block_com = "//", ["/*", "*/"]
    chain = []
    cur = ext.lower()
    while cur and cur in lang_rules and cur not in chain:
        chain.append(cur)
        cur = lang_rules[cur].get("inherits")
    for k in reversed(chain):
        r = lang_rules[k]
        merged_ignore.update(r.get("ignore", []))
        if "line_comment" in r:
            line_com = r["line_comment"]
        if "block_comment" in r:
            block_com = r["block_comment"]
    return merged_ignore, line_com, block_com

def strip_comments_and_strings(text, line_com, block_com):
    out, i, n = [], 0, len(text)
    b0, b1 = (block_com[0], block_com[1]) if (block_com and len(block_com) == 2) else ("", "")
    while i < n:
        if b0 and text.startswith(b0, i):
            end = text.find(b1, i + len(b0))
            if end == -1: end = n
            else: end += len(b1)
            out.append("\n" * text[i:end].count("\n"))
            i = end
        elif line_com and text.startswith(line_com, i):
            end = text.find("\n", i)
            if end == -1: end = n
            i = end
        elif text[i] in ('"', "'"):
            q = text[i]
            i += 1
            while i < n and text[i] != q:
                if text[i] == "\\": i += 1
                elif text[i] == "\n": out.append("\n")
                i += 1
            i += 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def apply_file_rules(rel_path, allow_exts, deny_dirs, include_prefixes):
    parts = set(Path(rel_path).parts[:-1])
    if parts & deny_dirs:
        return False
    if include_prefixes and not any(rel_path.startswith(p) for p in include_prefixes):
        return False
    return Path(rel_path).suffix.lower() in allow_exts

def forge_atlas(manifest_path="manifest.json", out_dir="."):
    t0 = time.time()
    cfg = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    lang_rules = {**DEFAULT_LANG_RULES, **cfg.get("lang_rules", {})}
    global_ignore = set(cfg.get("global_ignore_keywords", []))

    allow_exts = {e.lower() for e in cfg.get("allow_ext", list(lang_rules.keys()))}
    deny_dirs = set(cfg.get("deny_dir", [".git", "test", "tests", "testing", "docs", "doc", "examples", "third_party", "vendor", "build"]))
    max_files_per_ms = int(cfg.get("max_files_per_milestone", 400))
    max_single_kb = int(cfg.get("max_single_file_kb", 450))
    max_total_files = int(cfg.get("max_total_files", 3500))
    max_total_bytes = int(cfg.get("max_total_mb", 650)) * 1024 * 1024
    max_xref_bytes = int(cfg.get("max_xref_mb", 18)) * 1024 * 1024

    work_dir = Path("_forge_tmp")
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    all_files = {}
    sym_defs = defaultdict(list)
    sym_refs = defaultdict(list)

    for src in cfg["sources"]:
        repo_url = src["repo"]
        include_prefixes = src.get("include_paths", [])
        repo_extra_ignore = global_ignore | set(src.get("extra_ignore", []))

        for ms in src["milestones"]:
            if len(all_files) >= max_total_files:
                break
            tag, slug = ms["tag"], ms["slug"]
            clone_path = work_dir / slug
            print(f"[Forge] Shallow blobless clone: {repo_url} @ {tag} -> {slug}")
            run_cmd(["git", "clone", "--depth", "1", "--single-branch", "--branch", tag, repo_url, str(clone_path)])


            collected = []
            for root, dirs, files in os.walk(clone_path):
                dirs[:] = sorted(d for d in dirs if d not in deny_dirs)
                for fn in sorted(files):
                    full = Path(root) / fn
                    rel = full.relative_to(clone_path).as_posix()
                    if apply_file_rules(rel, allow_exts, deny_dirs, include_prefixes):
                        if full.stat().st_size <= max_single_kb * 1024:
                            collected.append((rel, full))
                            if len(collected) >= max_files_per_ms or (len(all_files) + len(collected)) >= max_total_files:
                                break
                if len(collected) >= max_files_per_ms or (len(all_files) + len(collected)) >= max_total_files:
                    break

            for rel, full in collected:
                try:
                    raw_text = full.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                raw_lines = raw_text.splitlines()
                if not raw_lines or len(raw_lines) > 12000:
                    continue

                ext = full.suffix.lower()
                ignore_set, line_com, block_com = resolve_ext_rule(ext, lang_rules, repo_extra_ignore)
                stripped_lines = strip_comments_and_strings(raw_text, line_com, block_com).splitlines()
                if len(stripped_lines) < len(raw_lines):
                    stripped_lines.extend([""] * (len(raw_lines) - len(stripped_lines)))

                fid = f"{slug}/{rel}"
                html_rel = f"{slug}/{rel}.html"
                all_files[fid] = {"label": fid, "url": html_rel, "lines": raw_lines}

                # Pass 1: Discover definitions & references on stripped code only
                for idx, code_line in enumerate(stripped_lines, 1):
                    defs_here = set()
                    for pat in STRUCTURAL_DEF_RULES:
                        m = pat.match(code_line)
                        if m and m.group(1) not in ignore_set:
                            sym = m.group(1)
                            defs_here.add(sym)
                            sym_defs[sym].append((fid, idx))
                    for tok in set(TOKEN_RE.findall(code_line)):
                        if tok not in ignore_set and tok not in defs_here:
                            sym_refs[tok].append((fid, idx))

    # Build bounded xref_index.js respecting max_xref_mb
    xref = {}
    file_syms = defaultdict(dict)
    for sym, defs in sorted(sym_defs.items(), key=lambda kv: len(kv[1])):
        refs = sym_refs.get(sym, [])
        if 1 <= len(defs) <= 45 and 1 <= (len(defs) + len(refs)) <= 240:
            xref[sym] = {
                "defs": [{"file": f, "line": l} for f, l in defs],
                "refs": [{"file": f, "line": l} for f, l in refs[:120]]
            }
            for f, l in defs:
                file_syms[f].setdefault(sym, l)
            for f, l in refs:
                file_syms[f].setdefault(sym, l)

    out_root = Path(out_dir)
    xref_payload = f"window.XREF_INDEX = {json.dumps(xref)};\n"
    
    while len(xref_payload.encode("utf-8")) > max_xref_bytes and xref:
        # Prune highest-frequency symbols first if xref exceeds budget
        noisiest = max(xref.keys(), key=lambda k: len(xref[k]["defs"]) + len(xref[k]["refs"]))
        del xref[noisiest]
        xref_payload = f"window.XREF_INDEX = {json.dumps(xref)};\n"

    # Pass 2: Render HTML pages (re-linking known symbols inside doc-comments automatically)
    emitted_bytes = len(xref_payload.encode("utf-8"))
    emitted_files = {}
    for fid in sorted(all_files.keys()):
        info = all_files[fid]
        local_syms = {s: l for s, l in file_syms[fid].items() if s in xref}
        rendered_lines = []
        for idx, line in enumerate(info["lines"], 1):
            esc = html.escape(line)
            def repl(m):
                w = m.group(1)
                return f'<a class="sym" href="#sym-{w}" data-sym="{w}">{w}</a>' if w in local_syms else w
            linked = TOKEN_RE.sub(repl, esc)
            rendered_lines.append(f'<div class="line" id="L{idx}"><a class="ln" href="#L{idx}">{idx}</a><span>{linked}</span></div>')

        page_html = (
            f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(fid)}</title>'
            f'<style>body{{background:#0d1117;color:#c9d1d9;font-family:monospace;font-size:13px;margin:0;padding:12px}}'
            f'.line{{display:flex;gap:12px;white-space:pre}}.ln{{color:#6e7681;text-decoration:none;min-width:48px;text-align:right;user-select:none}}'
            f'.sym{{color:#58a6ff;text-decoration:none}}.sym:hover{{text-decoration:underline}}</style></head>'
            f'<body><h3>{html.escape(fid)}</h3>\n' + "\n".join(rendered_lines) + "\n</body></html>"
        )
        page_bytes = len(page_html.encode("utf-8"))
        if emitted_bytes + page_bytes > max_total_bytes:
            print(f"[Forge] Reached {cfg.get('max_total_mb', 650)} MB GitHub Pages budget; stopping cleanly at {len(emitted_files)} files.")
            break
        target = out_root / info["url"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page_html, encoding="utf-8")
        emitted_bytes += page_bytes
        emitted_files[fid] = info

    Path(out_root / "xref_index.js").write_text(xref_payload, encoding="utf-8")
    links_html = "\n".join(f'<li><a href="{info["url"]}">{html.escape(fid)}</a></li>' for fid, info in sorted(emitted_files.items()))
    Path(out_root / "index.html").write_text(
        f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(cfg.get("title", "Architecture Explorer"))}</title>'
        f'<script src="xref_index.js"></script></head><body style="background:#0d1117;color:#c9d1d9;font-family:sans-serif;padding:20px;">'
        f'<h1>{html.escape(cfg.get("title", "Architecture Explorer"))}</h1>'
        f'<p>Indexed {len(emitted_files)} files &amp; {len(xref)} symbols ({emitted_bytes / (1024*1024):.1f} MB) in {time.time() - t0:.1f}s.</p>'
        f'<ul>{links_html}</ul></body></html>',
        encoding="utf-8"
    )
    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"[Forge] Done! {len(emitted_files)} files, {len(xref)} symbols, {emitted_bytes / (1024*1024):.1f} MB in {time.time() - t0:.1f}s.")

if __name__ == "__main__":
    forge_atlas(sys.argv[1] if len(sys.argv) > 1 else "manifest.json")
