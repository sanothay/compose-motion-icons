"""Rebuild graphify-out/graph.json from graphify's caches with docs linked to code.

graphify extracts code (AST) and docs/images (LLM) separately, so the same symbol ends up as
two unconnected nodes: `HeartIcon()` from Social.kt and `HeartIcon` from ICONS.md. This script
replays both caches (no LLM calls), then:

  1. merges every doc node that names a code symbol into that code node,
  2. links each docs/media/<Name>.gif to <Name>() by file name,
  3. links ICONS.md / README.md to the symbols they document,
  4. turns CHANGELOG.md into one node per release that `introduces` the icons it lists,
  5. labels external import stubs with their full name (kotlin.math.roundToInt, not roundtoint),

and writes graph.json, GRAPH_REPORT.md and graph.html.

Run from the repo root after any `/graphify` build or `--update`:
    $(cat graphify-out/.graphify_python) tools/graphify/link_docs.py

Community names live next to this script in community_labels.json: {"<anchor node id>": "Name"}.
"""
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from graphify.analyze import god_nodes, suggest_questions, surprising_connections
from graphify.build import build_from_json
from graphify.cache import check_semantic_cache
from graphify.cluster import cluster, score_all
from graphify.detect import detect
from graphify.export import to_json
from graphify.extract import collect_files, extract
from graphify.paths import out_path
from graphify.report import generate
from graphify.watch import _read_build_excludes, _read_build_gitignore

OUT = Path("graphify-out")
ROOT = Path((OUT / ".graphify_root").read_text(encoding="utf-8-sig").strip())
SPEC = Path.home() / ".claude/skills/graphify/references/extraction-spec.md"
ICON_SRC = "icons/src/commonMain/kotlin/"


def rel(p: str) -> str:
    p = p or ""
    return p[len(str(ROOT)) + 1:] if p.startswith(str(ROOT) + "/") else p


def load_extraction():
    det = detect(ROOT, extra_excludes=_read_build_excludes(out_path()), gitignore=_read_build_gitignore(out_path()))
    code = []
    for f in det["files"]["code"]:
        code.extend(collect_files(Path(f)) if Path(f).is_dir() else [Path(f)])
    ast = extract(code, cache_root=ROOT, root=ROOT)
    sem_files = [f for c in ("document", "paper", "image") for f in det["files"].get(c, [])]
    nodes, edges, hyper, missing = check_semantic_cache(sem_files, root=str(ROOT), prompt_file=str(SPEC))
    if missing:
        sys.exit(f"{len(missing)} doc/image file(s) have no cached extraction; run /graphify --update first: {missing[:5]}")
    for x in nodes + edges:
        x.setdefault("_origin", "semantic")
    return det, ast, {"nodes": nodes, "edges": edges, "hyperedges": hyper}


def link(ast: dict, sem: dict) -> tuple[dict, Counter]:
    stats = Counter()
    code_nodes = ast["nodes"]
    by_label = defaultdict(list)  # "HeartIcon" -> code node ids
    file_node = {}  # relative path -> file node id
    for n in code_nodes:
        by_label[n["label"].removesuffix("()")].append(n["id"])
        if n["label"] == Path(n.get("source_file") or "").name:
            file_node[rel(n["source_file"])] = n["id"]

    def code_id(name: str, prefer: str = ICON_SRC):
        ids = by_label.get(name, [])
        hits = [i for i in ids if rel(next(n for n in code_nodes if n["id"] == i)["source_file"]).startswith(prefer)]
        return (hits or ids or [None])[0]

    # 1. Merge doc nodes that name a code symbol into that code node.
    alias, alias_doc = {}, {}
    for n in sem["nodes"]:
        src = rel(n["source_file"])
        if src in ("ICONS.md", "README.md"):
            target = code_id(n["label"]) or code_id(n["label"], prefer="gallery/")
            if n["label"].endswith(".kt"):
                target = next((i for p, i in file_node.items() if p.endswith("/" + n["label"])), None)
            if target:
                alias[n["id"]] = target
                alias_doc[n["id"]] = src
    stats["doc nodes merged into code"] = len(alias)
    sem["nodes"] = [n for n in sem["nodes"] if n["id"] not in alias]
    for e in sem["edges"]:
        e["source"], e["target"] = alias.get(e["source"], e["source"]), alias.get(e["target"], e["target"])
    for h in sem["hyperedges"]:
        for k in ("nodes", "members"):
            if isinstance(h.get(k), list):
                h[k] = [alias.get(m, m) for m in h[k]]

    new_edges = []
    seen = {(e["source"], e["target"], e["relation"]) for e in sem["edges"]}

    def add(s, t, relation, src_file, loc=None, conf="EXTRACTED", score=1.0):
        if not s or not t or s == t or (s, t, relation) in seen:
            return False
        seen.add((s, t, relation))
        new_edges.append({"source": s, "target": t, "relation": relation, "confidence": conf,
                          "confidence_score": score, "source_file": src_file, "source_location": loc,
                          "weight": 1.0, "_origin": "semantic"})
        return True

    doc_root = {"ICONS.md": "icons_registry", "README.md": "readme"}
    for old, target in alias.items():
        # 3. Keep the provenance the merge removed: the doc documents the symbol.
        doc = alias_doc[old]
        stats["doc -> code documents edges"] += add(doc_root[doc], target, "documents", doc)

    # 2. GIF previews depict the icon of the same name.
    for n in sem["nodes"]:
        src = rel(n["source_file"])
        m = re.fullmatch(r"docs/media/(\w+)\.gif", src)
        if m and (t := code_id(m.group(1))):
            stats["gif -> icon depicts edges"] += add(n["id"], t, "depicts", src)
        n["source_file"] = src

    # The ICONS.md "icons/src/commonMain" node contains the source files under it.
    for p, fid in file_node.items():
        if p.startswith("icons/src/commonMain/"):
            stats["source dir -> file edges"] += add("icons_src_commonmain", fid, "contains", "ICONS.md")

    # 4. CHANGELOG.md: one node per release. The oldest release naming a symbol introduces it;
    #    later releases that name it again only mention it. The file lists newest first.
    release, refs = None, []
    for i, line in enumerate((ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines(), 1):
        if m := re.match(r"##\s+(\S+)\s*(\(.*\))?", line):
            release = f"changelog_release_{m.group(1).replace('.', '_')}"
            sem["nodes"].append({"id": release, "label": f"Release {m.group(1)} {m.group(2) or ''}".strip(),
                                 "file_type": "document", "source_file": "CHANGELOG.md",
                                 "source_location": f"L{i}", "_origin": "semantic"})
            add("changelog", release, "contains", "CHANGELOG.md", f"L{i}")
            stats["release nodes"] += 1
        elif release:
            refs += [(release, code_id(sym), f"L{i}") for sym in re.findall(r"`(\w+)`", line)]
    introduced, linked = set(), set()
    for rel_id, sym_id, loc in reversed(refs):  # oldest release first
        if (rel_id, sym_id) in linked:
            continue
        linked.add((rel_id, sym_id))
        relation = "mentions" if sym_id in introduced else "introduces"
        introduced.add(sym_id)
        stats[f"release -> symbol {relation} edges"] += add(rel_id, sym_id, relation, "CHANGELOG.md", loc)

    # 6. Web gallery <-> Kotlin. Each edge is backed by a line in the file named.
    def line_of(path: str, pattern: str):
        for i, l in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1):
            if re.search(pattern, l):
                return f"L{i}"
        return None

    ids = {n["id"] for n in code_nodes} | {n["id"] for n in sem["nodes"]}
    G_ = "gallery/src/"
    pkg = "kotlin_io_github_zainkhalid91_motionicons_gallery"
    build, record = "gallery_build_gradle", f"gallery_src_desktopmain_{pkg}_record_record"
    wasm_main = f"gallery_src_wasmjsmain_{pkg}_main_main"
    manifest = f"gallery_src_commonmain_{pkg}_iconcatalog_iconcatalog_previewmanifest"
    web_test = f"gallery_src_desktoptest_{pkg}_registrytest_registrytest_webpreviewisuptodate"
    index, page404 = "gallery_src_wasmjsmain_resources_index", "gallery_src_wasmjsmain_resources_404"
    web = [
        (build, "gallery_js", "builds", "gallery/build.gradle.kts", r'outputModuleName\.set\("gallery"\)'),
        ("gallery_js", wasm_main, "runs", G_ + f"wasmJsMain/kotlin/io/github/zainkhalid91/motionicons/gallery/Main.kt", r"^fun main"),
        (wasm_main, index, "mounts_into", G_ + "wasmJsMain/kotlin/io/github/zainkhalid91/motionicons/gallery/Main.kt", r'getElementById\("playground-app"\)'),
        (build, "sizes_json", "writes", "gallery/build.gradle.kts", r'"sizes\.json"'),
        (build, "preview_icons_json", "copies", "gallery/build.gradle.kts", r'"icons\.json"'),
        (record, "preview_icons_json", "writes", G_ + "desktopMain/kotlin/io/github/zainkhalid91/motionicons/gallery/Record.kt", r'"icons\.json"'),
        (manifest, "preview_icons_json", "generates", G_ + "commonMain/kotlin/io/github/zainkhalid91/motionicons/gallery/IconCatalog.kt", r"fun previewManifest"),
        (web_test, "preview_icons_json", "verifies", G_ + "desktopTest/kotlin/io/github/zainkhalid91/motionicons/gallery/RegistryTest.kt", r"icons\.json is stale"),
    ]
    for s, t, relation, path, pattern in web:
        if s in ids and t in ids:
            stats["web <-> kotlin edges"] += add(s, t, relation, path, line_of(path, pattern))
        else:
            print(f"warning: skipped {s} -{relation}-> {t}: node missing", file=sys.stderr)
    # Preview GIFs a page names literally (img src or the icon wall list) -> the GIF's node.
    # GIF node ids are not uniform (docs_media_x_gif vs docs_media_x), so look them up by file.
    gif_node = {Path(n["source_file"]).stem: n["id"] for n in sem["nodes"]
                if re.fullmatch(r"docs/media/\w+\.gif", rel(n["source_file"]))}
    for page_id, path in ((index, G_ + "wasmJsMain/resources/index.html"), (page404, G_ + "wasmJsMain/resources/404.html")):
        for i, l in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1):
            names = re.findall(r"preview/(\w+Icon)\.gif", l)
            if "wallIcons" in l or re.match(r"\s*'\w+Icon'", l):
                names += re.findall(r"'(\w+Icon)'", l)
            for name in names:
                if name not in gif_node:
                    print(f"warning: {path}:{i} shows {name}.gif, which has no node", file=sys.stderr)
                stats["page -> preview gif edges"] += add(page_id, gif_node.get(name), "shows", path, f"L{i}")

    sem["edges"] += new_edges
    return sem, stats


# Communities graphify's clustering lumps together that are two concerns. Members whose source
# file matches `move` go to a new community, named in community_labels.json by their anchor.
SPLITS = [
    {"anchor": "icons_src_commonmain_kotlin_io_github_zainkhalid91_motionicons_internal_iconcanvas",
     "move": ("ICONS.md", "CHANGELOG.md", "gallery/src/commonMain/kotlin/io/github/zainkhalid91/motionicons/gallery/IconCatalog.kt")},
]


def split_communities(G, communities: dict) -> int:
    done = 0
    for s in SPLITS:
        cid = next((c for c, m in communities.items() if s["anchor"] in m), None)
        if cid is None:
            continue
        moved = [m for m in communities[cid] if rel(G.nodes[m].get("source_file") or "") in s["move"]]
        if moved and len(moved) < len(communities[cid]):
            communities[cid] = [m for m in communities[cid] if m not in moved]
            communities[max(communities) + 1] = moved
            done += 1
    return done


def main():
    det, ast, sem = load_extraction()
    sem, stats = link(ast, sem)
    seen = {n["id"] for n in ast["nodes"]}
    nodes = list(ast["nodes"]) + [n for n in sem["nodes"] if n["id"] not in seen]
    extraction = {"nodes": nodes, "edges": ast["edges"] + sem["edges"], "hyperedges": sem["hyperedges"],
                  "input_tokens": 0, "output_tokens": 0}

    G = build_from_json(extraction, root=str(ROOT), directed=False)
    # 5. External import stubs: label with the fully qualified name the import edge carries.
    fqn = {e["target"]: e["metadata"]["target_fqn"] for e in ast["edges"]
           if e.get("relation") == "imports" and (e.get("metadata") or {}).get("target_fqn")}
    for nid, data in G.nodes(data=True):
        if data.get("external") and nid in fqn:
            data["label"] = fqn[nid]
            stats["external stubs relabelled"] += 1

    communities = cluster(G)
    stats["communities split"] = split_communities(G, communities)
    cohesion = score_all(G, communities)
    labels = {}
    for cid, members in communities.items():
        real = [m for m in members if not G.nodes[m].get("external")]
        top = max(real or members, key=G.degree)
        labels[cid] = G.nodes[top].get("label", top)
    override = Path(__file__).with_name("community_labels.json")  # optional {"<anchor node id>": "Name"}
    if override.exists():
        names = json.loads(override.read_text())
        for cid, members in communities.items():
            for nid, name in names.items():
                if nid in members:
                    labels[cid] = name
                    break

    gods, surprises = god_nodes(G), surprising_connections(G, communities)
    questions = suggest_questions(G, communities, labels)
    if not to_json(G, communities, str(OUT / "graph.json"), force=True, community_labels=labels):
        sys.exit("graph.json was not written")
    (OUT / "GRAPH_REPORT.md").write_text(generate(G, communities, cohesion, labels, gods, surprises, det,
                                                  {"input": 0, "output": 0}, str(ROOT),
                                                  suggested_questions=questions), encoding="utf-8")
    (OUT / ".graphify_labels.json").write_text(json.dumps({str(k): v for k, v in labels.items()}))
    subprocess.run(["graphify", "export", "html"], check=True, capture_output=True)
    for k, v in stats.items():
        print(f"{k}: {v}")
    print(f"Graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges, {len(communities)} communities")


if __name__ == "__main__":
    main()
