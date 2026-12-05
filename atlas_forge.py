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

      # Shared Client-Side AES-GCM Encrypted PDF Vault (IndexedDB + Web Crypto, 100% Browser-Local)
    VAULT_WIDGET_HTML = """
<div id="forge-vault-drawer" style="display:none;position:fixed;left:18px;bottom:18px;width:430px;max-height:70vh;overflow:auto;background:#161b22;border:1px solid #a371f7;border-radius:8px;padding:12px;z-index:1000;font-family:sans-serif;color:#c9d1d9;box-shadow:0 8px 28px rgba(0,0,0,.7);">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
    <strong style="color:#a371f7;">🔐 Local AES-GCM PDF Vault (Zero-Server)</strong>
    <button onclick="document.getElementById('forge-vault-drawer').style.display='none'" style="background:#21262d;color:#c9d1d9;border:1px solid #30363d;border-radius:4px;cursor:pointer;">✕</button>
  </div>
  <div style="display:flex;gap:6px;margin-bottom:8px;flex-wrap:wrap;">
    <select id="fv-lock-mode" onchange="document.getElementById('fv-pass').style.display=this.value==='custom'?'inline-block':'none'" style="background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:4px;padding:4px;">
      <option value="default">Default Device Lock</option>
      <option value="custom">Custom Password Lock</option>
    </select>
    <input id="fv-pass" type="password" placeholder="Enter custom password..." style="display:none;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:4px;padding:4px;flex:1;">
    <input id="fv-file" type="file" accept="application/pdf" multiple onchange="fvStoreFiles(this.files)" style="font-size:11px;max-width:190px;">
  </div>
  <div id="fv-status" style="font-size:11px;color:#8b949e;margin-bottom:6px;">Stored locally in browser IndexedDB (never uploaded to GitHub).</div>
  <div id="fv-list" style="display:flex;flex-direction:column;gap:5px;font-size:12px;"></div>
</div>
<script>
const FV_DB="ForgeLocalPdfVault",FV_STORE="pdfs";
function fvOpenDB(){return new Promise((res,rej)=>{const r=indexedDB.open(FV_DB,1);r.onupgradeneeded=()=>r.result.createObjectStore(FV_STORE,{keyPath:"id",autoIncrement:true});r.onsuccess=()=>res(r.result);r.onerror=()=>rej(r.error);});}
async function fvDeriveKey(mode,salt){const raw=mode==="custom"?(document.getElementById("fv-pass").value||"default-key"):"forge-default-local-key";const km=await crypto.subtle.importKey("raw",new TextEncoder().encode(raw),"PBKDF2",false,["deriveKey"]);return crypto.subtle.deriveKey({name:"PBKDF2",salt,iterations:80000,hash:"SHA-256"},km,{name:"AES-GCM",length:256},false,["encrypt","decrypt"]);}
async function fvStoreFiles(files){const mode=document.getElementById("fv-lock-mode").value;const db=await fvOpenDB();for(const f of files){const buf=await f.arrayBuffer();const salt=crypto.getRandomValues(new Uint8Array(16)),iv=crypto.getRandomValues(new Uint8Array(12));const key=await fvDeriveKey(mode,salt);const ct=await crypto.subtle.encrypt({name:"AES-GCM",iv},key,buf);const tx=db.transaction(FV_STORE,"readwrite");tx.objectStore(FV_STORE).add({name:f.name,mode,salt:Array.from(salt),iv:Array.from(iv),data:ct,ts:new Date().toLocaleString()});await new Promise(r=>tx.oncomplete=r);}fvRefresh();}
async function fvOpenItem(id){const db=await fvOpenDB();const rec=await new Promise(r=>{const q=db.transaction(FV_STORE).objectStore(FV_STORE).get(id);q.onsuccess=()=>r(q.result);});try{const key=await fvDeriveKey(rec.mode,new Uint8Array(rec.salt));const pt=await crypto.subtle.decrypt({name:"AES-GCM",iv:new Uint8Array(rec.iv)},key,rec.data);window.open(URL.createObjectURL(new Blob([pt],{type:"application/pdf"})),"_blank");}catch(e){alert("Decryption failed: check Custom Password.");}}
async function fvDelItem(id){const db=await fvOpenDB();const tx=db.transaction(FV_STORE,"readwrite");tx.objectStore(FV_STORE).delete(id);tx.oncomplete=fvRefresh;}
async function fvRefresh(){const db=await fvOpenDB();const items=await new Promise(r=>{const q=db.transaction(FV_STORE).objectStore(FV_STORE).getAll();q.onsuccess=()=>r(q.result||[]);});const box=document.getElementById("fv-list");box.innerHTML=items.length?items.map(it=>`<div style="display:flex;justify-content:space-between;align-items:center;background:#0d1117;border:1px solid #30363d;padding:5px 8px;border-radius:4px;"><span>${it.mode==="custom"?"🔑":"🔒"} ${it.name}</span><span><button onclick="fvOpenItem(${it.id})" style="color:#3fb950;background:none;border:1px solid #30363d;border-radius:3px;cursor:pointer;margin-right:4px;">Open</button><button onclick="fvDelItem(${it.id})" style="color:#f85149;background:none;border:1px solid #30363d;border-radius:3px;cursor:pointer;">✕</button></span></div>`).join(""):"<div style='color:#8b949e;'>No encrypted PDFs stored yet.</div>";}
</script>
"""

    # Pass 2: Render HTML pages with Sticky Top Function/Block Outline Bar + DEF/REF Drawer + Local PDF Vault
    emitted_bytes = len(xref_payload.encode("utf-8"))
    emitted_files = {}
    defs_by_file = defaultdict(list)
    for sym, ent in xref.items():
        for d in ent["defs"]:
            defs_by_file[d["file"]].append((sym, d["line"]))

    for fid in sorted(all_files.keys()):
        info = all_files[fid]
        local_syms = {s: l for s, l in file_syms[fid].items() if s in xref}
        rel_root = "../" * fid.count("/")
        file_blocks = sorted(defs_by_file.get(fid, []), key=lambda x: x[1])

        top_bar = (
            '<div style="position:sticky;top:0;z-index:50;background:#161b22;border-bottom:1px solid #30363d;padding:7px 12px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-family:sans-serif;font-size:12px;">'
            f'<a href="{rel_root}index.html" style="color:#3fb950;font-weight:bold;text-decoration:none;">&larr; Index</a>'
            '<button onclick="document.getElementById(\'forge-vault-drawer\').style.display=\'block\';fvRefresh();" style="background:#21262d;color:#a371f7;border:1px solid #a371f7;border-radius:4px;padding:2px 8px;cursor:pointer;font-weight:bold;">🔐 PDF Vault</button>'
            '<span style="color:#8b949e;">Blocks:</span>'
            + "".join(f'<a href="#L{ln}" style="background:#21262d;color:#79c0ff;border:1px solid #30363d;padding:1px 7px;border-radius:12px;text-decoration:none;">{html.escape(sym)}<small style="color:#8b949e;">:{ln}</small></a>' for sym, ln in file_blocks[:45])
            + '</div>'
        )

        rendered_lines = []
        for idx, line in enumerate(info["lines"], 1):
            esc = html.escape(line)
            def repl(m):
                w = m.group(1)
                if w not in local_syms:
                    return w
                defs = xref[w]["defs"]
                tgt = defs[0] if defs else {"file": fid, "line": local_syms[w]}
                return f'<a class="sym" href="{rel_root}{tgt["file"]}.html#L{tgt["line"]}" data-sym="{w}">{w}</a>'

            linked = TOKEN_RE.sub(repl, esc)
            rendered_lines.append(f'<div class="line" id="L{idx}"><a class="ln" href="#L{idx}">{idx}</a><span>{linked}</span></div>')

        xref_drawer = (
            f'<script src="{rel_root}xref_index.js"></script>'
            '<div id="xref-pop" style="display:none;position:fixed;right:18px;bottom:18px;width:440px;max-height:65vh;overflow:auto;background:#161b22;border:1px solid #58a6ff;border-radius:8px;padding:12px;z-index:999;font-family:sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.6);">'
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;"><strong id="xref-title" style="color:#58a6ff;"></strong><button onclick="document.getElementById(\'xref-pop\').style.display=\'none\'" style="background:#21262d;color:#c9d1d9;border:1px solid #30363d;border-radius:4px;cursor:pointer;">✕</button></div>'
            '<div id="xref-body" style="font-size:12px;line-height:1.5;"></div></div>'
            '<script>'
            'function hiLine(){const h=location.hash;if(h&&h.startsWith("#L")){document.querySelectorAll(".line.hi").forEach(e=>e.classList.remove("hi"));const el=document.querySelector(h);if(el){el.classList.add("hi");el.scrollIntoView({block:"center"});}}}'
            'window.addEventListener("hashchange",hiLine);window.addEventListener("DOMContentLoaded",hiLine);'
            'document.addEventListener("click",e=>{const a=e.target.closest("a.sym");if(!a)return;e.preventDefault();const s=a.dataset.sym,ent=(window.XREF_INDEX||{})[s];if(!ent)return;'
            'document.getElementById("xref-title").textContent=`Symbol: ${s} (${ent.defs.length} DEF, ${ent.refs.length} REF)`;'
            'const mk=(list,tag,col)=>list.map(x=>`<div><span style="background:${col};color:#0d1117;padding:1px 5px;border-radius:3px;font-weight:bold;font-size:10px;">${tag}</span> <a href="' + rel_root + '${x.file}.html#L${x.line}" style="color:#79c0ff;text-decoration:none;">${x.file}:${x.line}</a></div>`).join("");'
            'document.getElementById("xref-body").innerHTML=mk(ent.defs,"DEF","#3fb950")+mk(ent.refs,"REF","#58a6ff");'
            'document.getElementById("xref-pop").style.display="block";});'
            '</script>'
        )

        page_html = (
            f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(fid)}</title>'
            f'<style>body{{background:#0d1117;color:#c9d1d9;font-family:monospace;font-size:13px;margin:0}}'
            f'.line{{display:flex;gap:12px;white-space:pre;padding:0 12px}}.line.hi{{background:rgba(210,153,34,0.28);border-left:3px solid #d29922}}'
            f'.ln{{color:#6e7681;text-decoration:none;min-width:48px;text-align:right;user-select:none}}'
            f'.sym{{color:#58a6ff;text-decoration:none;cursor:pointer}}.sym:hover{{text-decoration:underline;background:rgba(88,166,255,0.15)}}</style></head>'
            f'<body>{top_bar}<h3 style="padding:10px 12px 4px;margin:0;">{html.escape(fid)}</h3>\n' + "\n".join(rendered_lines) + f'\n{xref_drawer}{VAULT_WIDGET_HTML}</body></html>'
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
    by_slug = defaultdict(list)
    for fid, info in sorted(emitted_files.items()):
        by_slug[fid.split("/", 1)[0]].append((fid, info))

    ms_links = []
    for slug, items in sorted(by_slug.items()):
        sub_links = "\n".join(f'<li><a href="{info["url"].split("/", 1)[1]}" style="color:#58a6ff;text-decoration:none;">{html.escape(fid)}</a></li>' for fid, info in items)
        Path(out_root / slug / "index.html").write_text(
            f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(slug)}</title></head>'
            f'<body style="background:#0d1117;color:#c9d1d9;font-family:sans-serif;padding:20px;">'
            f'<a href="../index.html" style="color:#3fb950;">&larr; All Milestones</a><h1>{html.escape(slug)} ({len(items)} files)</h1><ul>{sub_links}</ul></body></html>',
            encoding="utf-8"
        )
        ms_links.append(f'<li><a href="{slug}/index.html" style="color:#58a6ff;font-weight:bold;text-decoration:none;">{html.escape(slug)} ({len(items)} files)</a></li>')

    Path(out_root / "index.html").write_text(
        f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(cfg.get("title", "Architecture Explorer"))}</title>'
        f'<script src="xref_index.js"></script></head><body style="background:#0d1117;color:#c9d1d9;font-family:sans-serif;padding:20px;">'
        f'<div style="display:flex;justify-content:space-between;align-items:center;"><h1>{html.escape(cfg.get("title", "Architecture Explorer"))}</h1>'
        f'<button onclick="document.getElementById(\'forge-vault-drawer\').style.display=\'block\';fvRefresh();" style="background:#21262d;color:#a371f7;border:1px solid #a371f7;border-radius:6px;padding:8px 14px;cursor:pointer;font-weight:bold;">🔐 Open Local AES-GCM PDF Vault</button></div>'
        f'<p>Indexed {len(emitted_files)} files &amp; {len(xref)} symbols ({emitted_bytes / (1024 * 1024):.1f} MB) in {time.time() - t0:.1f}s.</p>'
        f'<ul style="line-height:1.9;">' + "\n".join(ms_links) + f'</ul>{VAULT_WIDGET_HTML}</body></html>',
        encoding="utf-8"
    )

    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"[Forge] Done! {len(emitted_files)} files, {len(xref)} symbols, {emitted_bytes / (1024 * 1024):.1f} MB in {time.time() - t0:.1f}s.")

if __name__ == "__main__":
    forge_atlas(sys.argv[1] if len(sys.argv) > 1 else "manifest.json")
