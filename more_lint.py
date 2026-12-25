#!/usr/bin/env python3
"""
more-lint — check a More Protocol memory store for drift, staleness,
and missing pieces.

    python3 more_lint.py                  # lints $MORE_PATH
    python3 more_lint.py /path/to/store
    python3 more_lint.py --strict         # warnings also fail

Exit status: 0 when clean (or warnings only); 1 on any ERROR, or on any
WARN when --strict is given.

Checks, by level:

  ERROR  the store or a memory is malformed against the spec — missing
         MORE.md/MEMORY.md, missing required frontmatter fields, unknown
         type/trust/status, duplicate ids, deprecated without a reason,
         index links that point nowhere.
  WARN   drift the spec says to correct — legacy field names, handoffs
         past their expiry or untouched for weeks, resolved handoffs not
         yet deprecated, memories missing from the index, index entries
         that have grown too long, a focus nothing is tagged with, a newest
         journal entry too long to load every session, a look back that is
         due, uncommitted or unpushed changes, an overdue assessment.
  INFO   things worth knowing that are not wrong — files outside the spec
         (no frontmatter), unknown extra fields, a nested store or repo,
         a handoff body without the recommended sections, a handoff that
         belongs to no focus, a conversation nobody has returned to.
"""

import argparse
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("more-lint needs PyYAML:  pip install pyyaml")

SPEC_VERSION = "0.9"
SAME_FORMAT  = {"0.7", "0.8", "0.9"}   # v0.8 and v0.9 changed no required field

TYPES          = {"user", "feedback", "project", "reference", "experience",
                  "handoff", "constraint", "journal"}
TRUST          = {"confirmed", "observed", "inferred"}
AUTHORS        = {"human", "ai", "joint"}
STATUS_BASE    = {"active", "deprecated"}
STATUS_HANDOFF = STATUS_BASE | {"partial", "parked", "resolved", "superseded", "expired"}
CORE           = ("id", "type", "trust", "status", "created", "author", "subject")
KNOWN = set(CORE) | {"updated", "tags", "deprecated_reason", "expires", "history",
                     "scope", "project", "exempt", "mirror_of", "mirrors", "system"}
LEGACY = {
    "expires_after": "use `expires: YYYY-MM-DD` (v0.7)",
    "mirrored_to":   "use `mirrors: [more://...]` (v0.7)",
    "mirrored_from": "use `mirror_of: more://...` (v0.7)",
    "mirror_policy": "policy belongs in a feedback memory; the pointer is `mirrors`/`mirror_of` (v0.7)",
    "date":          "journal entries use `created:` (v0.7)",
    "session":       "journal entries use `subject:` (v0.7)",
    "thread":        "use `tags:`",
}
JOURNAL_SECTIONS = ("Tone", "What we built", "What mattered", "Something to carry forward")
HANDOFF_SECTIONS = ("Where we are", "What's unsettled", "What to do next", "Resolutions")
ROOT_NON_MEMORY  = {"MEMORY.md", "MORE.md", "README.md"}

FM_RE   = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.S)
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s#]+)(?:#[^)]*)?\)")
URI_RE  = re.compile(r"^more://(\./|[^\s/]+(/[^\s/]+)*/)[A-Za-z0-9._-]+$")
LAST_LOOK_RE = re.compile(r"\bLast look:\**\s*(\d{4}-\d{2}-\d{2})", re.I)
MAX_FOCUSES = 12
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


# ── helpers ───────────────────────────────────────────────────────────────────

def to_date(v):
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def frontmatter(text):
    m = FM_RE.match(text)
    if not m:
        return None, text
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        return {"__error__": str(e).splitlines()[0]}, text[m.end():]
    if not isinstance(fm, dict):
        return {"__error__": "frontmatter is not a mapping"}, text[m.end():]
    return fm, text[m.end():]


def tags_of(fm):
    t = fm.get("tags") or []
    return {str(x) for x in (t if isinstance(t, list) else [t])}


def split_focus(text):
    """Split the index into (everything else, the lines under `## Focus`)."""
    rest, focus, inside = [], [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == "focus"
        (focus if inside else rest).append(line)
    return "\n".join(rest), focus


def focus_rows(lines):
    """[(name, [other words], start-with target or None)] from the focus table."""
    rows = []
    for line in lines:
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        name = cells[0].strip("`* ")
        if not name or name.lower() == "focus" or set(name) <= set("-: "):
            continue
        also = [w.strip() for w in cells[1].split(",") if w.strip()] if len(cells) > 1 else []
        link = LINK_RE.search(cells[2]) if len(cells) > 2 else None
        rows.append((name, also, link.group(1) if link else None))
    return rows


def headings(body):
    return {l[3:].strip() for l in body.splitlines() if l.startswith("## ")}


def is_nested(root, d):
    return d != root and ((d / "MORE.md").exists() or (d / ".git").exists())


def walk(root):
    """Yield (path, rel) for every .md under root, skipping nested stores/repos."""
    nested = set()
    for p in sorted(root.rglob("*.md")):
        rel = p.relative_to(root)
        if any(x in (".git", "node_modules") for x in rel.parts):
            continue
        skip = False
        for i in range(1, len(rel.parts)):
            d = root.joinpath(*rel.parts[:i])
            if is_nested(root, d):
                nested.add(d.relative_to(root))
                skip = True
                break
        if not skip:
            yield p, rel
    walk.nested = nested


class Lint:
    def __init__(self):
        self.items = []

    def error(self, where, msg): self.items.append(("ERROR", str(where), msg))
    def warn(self, where, msg):  self.items.append(("WARN", str(where), msg))
    def info(self, where, msg):  self.items.append(("INFO", str(where), msg))

    def count(self, level):
        return sum(1 for l, _, _ in self.items if l == level)


# ── checks ────────────────────────────────────────────────────────────────────

def check_root(root, L, args):
    more = root / "MORE.md"
    if not more.exists():
        L.error("MORE.md", "missing — every conforming store needs a protocol identifier")
    else:
        fm, _ = frontmatter(more.read_text(errors="replace"))
        if not fm:
            L.error("MORE.md", "no frontmatter (needs protocol, version, store_type)")
        else:
            if fm.get("protocol") != "more":
                L.error("MORE.md", "`protocol:` must be `more`")
            v = str(fm.get("version", "")).strip()
            if not v:
                L.error("MORE.md", "`version:` missing")
            elif v not in SAME_FORMAT:
                L.info("MORE.md", f"store declares v{v}; this linter checks against v{SPEC_VERSION}")
            if fm.get("store_type") not in {"personal", "shared", "reference-only"}:
                L.warn("MORE.md", "`store_type:` should be personal | shared | reference-only")
    idx = root / "MEMORY.md"
    if not idx.exists():
        L.error("MEMORY.md", "missing — the index is the entry point")
        return
    n = len(idx.read_text(errors="replace").splitlines())
    if n > 200:
        L.warn("MEMORY.md", f"{n} lines — spec recommends keeping the index under 200")
    for i, line in enumerate(idx.read_text(errors="replace").splitlines(), 1):
        if not re.match(r"\s*(?:[-*]|\|)\s*\**\[", line):
            continue
        # Count what a reader sees: a link's path isn't content.
        shown = len(re.sub(r"\]\([^)]*\)", "]", line).strip())
        if shown > args.entry_chars:
            name = re.search(r"\[([^\]]*)\]", line).group(1)
            L.warn("MEMORY.md", f"line {i} ({name}) is {shown} characters — aim for about 200; keep results and state in the file")


def record_id(mid, where, ids, L, defaulted=False):
    """Note a memory's id, and report it if another memory already has it.

    `defaulted` marks a journal entry with no `id:`: the spec gives it
    `journal-{created}`, so two entries on one day collide unless one sets
    its own id.
    """
    if mid not in ids:
        ids[mid] = (where, defaulted)
        return
    other, other_defaulted = ids[mid]
    msg = f"duplicate id `{mid}` (also in {other})"
    if defaulted or other_defaulted:
        msg += " — a journal entry without `id:` defaults to `journal-{created}`; give one of them an explicit `id:`"
    L.error(where, msg)


def check_memory(rel, fm, body, L, today, args, ids):
    where = str(rel)
    if "__error__" in fm:
        L.error(where, f"frontmatter does not parse: {fm['__error__']}")
        return None
    t = fm.get("type")
    if t is None:
        L.info(where, "frontmatter without `type:` — outside the spec, not checked")
        return None
    if t not in TYPES:
        L.warn(where, f"unknown type `{t}` (spec types: {', '.join(sorted(TYPES))})")
        return None

    for k, hint in LEGACY.items():
        if k in fm:
            L.warn(where, f"legacy field `{k}` — {hint}")
    for k in fm:
        if k not in KNOWN and k not in LEGACY:
            L.info(where, f"extra field `{k}` (not in the spec — fine if intentional)")

    created = to_date(fm.get("created"))
    updated = to_date(fm.get("updated")) if "updated" in fm else None
    if "created" in fm and not created:
        L.error(where, f"`created:` is not a YYYY-MM-DD date: {fm.get('created')!r}")
    if "updated" in fm and not updated:
        L.error(where, f"`updated:` is not a YYYY-MM-DD date: {fm.get('updated')!r}")
    if created and updated and updated < created:
        L.error(where, "`updated:` is earlier than `created:`")

    # journal: lightweight frontmatter
    if t == "journal":
        for k in ("created", "subject"):
            if k not in fm:
                L.error(where, f"journal entry missing `{k}:`")
        if fm.get("trust", "confirmed") != "confirmed":
            L.info(where, "journal `trust` is always confirmed; the field can be omitted")
        if fm.get("id") is not None:
            record_id(fm["id"], where, ids, L)
        elif created:
            record_id(f"journal-{created.isoformat()}", where, ids, L, defaulted=True)
        secs = headings(body)
        if not any(any(s.startswith(j) for s in secs) for j in JOURNAL_SECTIONS):
            L.info(where, "journal body has none of the recommended sections (Tone / What we built / What mattered / Something to carry forward)")
        return t

    # everything else: core fields
    for k in CORE:
        if k not in fm:
            L.error(where, f"missing required field `{k}:`")
    if fm.get("id") is not None:
        record_id(fm["id"], where, ids, L)
    if "trust" in fm and fm["trust"] not in TRUST:
        L.error(where, f"unknown trust `{fm['trust']}`")
    if "author" in fm and fm["author"] not in AUTHORS:
        L.error(where, f"unknown author `{fm['author']}`")
    status = fm.get("status")
    valid = STATUS_HANDOFF if t == "handoff" else STATUS_BASE
    if status is not None and status not in valid:
        L.error(where, f"status `{status}` is not valid for type `{t}` ({' | '.join(sorted(valid))})")
    if status in {"deprecated", "expired"} and not fm.get("deprecated_reason"):
        L.error(where, f"status `{status}` requires `deprecated_reason:`")
    if status == "superseded":
        hist = fm.get("history") or []
        has_ptr = fm.get("deprecated_reason") or any(isinstance(h, dict) and h.get("superseded") for h in hist)
        if not has_ptr:
            L.warn(where, "superseded handoff should point at its successor (history.superseded or deprecated_reason)")

    for k in ("mirror_of",):
        if k in fm and not URI_RE.match(str(fm[k])):
            L.warn(where, f"`{k}:` should be a more:// URI, got {fm[k]!r}")
    if "mirrors" in fm:
        vals = fm["mirrors"] if isinstance(fm["mirrors"], list) else [fm["mirrors"]]
        for v in vals:
            if not URI_RE.match(str(v)):
                L.warn(where, f"`mirrors:` entry should be a more:// URI, got {v!r}")

    if t == "constraint":
        scope = fm.get("scope")
        if scope not in {"global", "project"}:
            L.error(where, "constraint needs `scope: global | project`")
        if scope == "project":
            if not fm.get("project"):
                L.error(where, "project-scoped constraint needs `project: owner/repo`")
            elif not REPO_RE.match(str(fm["project"])):
                L.warn(where, f"`project:` should be owner/repo, got {fm['project']!r}")
        if scope == "global" and "exempt" in fm:
            for v in (fm["exempt"] or []):
                if not REPO_RE.match(str(v)):
                    L.warn(where, f"`exempt:` entry should be owner/repo, got {v!r}")
        if scope == "project" and "exempt" in fm:
            L.warn(where, "`exempt:` only applies to global constraints")
        if fm.get("trust") != "confirmed":
            L.warn(where, "constraint trust is always `confirmed`")
        if fm.get("author") != "human":
            L.warn(where, "constraints are human-authored; `author:` should be `human`")

    if t == "handoff":
        last = updated or created
        expires = to_date(fm.get("expires")) if "expires" in fm else None
        if "expires" in fm and not expires:
            L.error(where, f"`expires:` is not a YYYY-MM-DD date: {fm.get('expires')!r}")
        if status in {"active", "partial"}:
            if expires and expires < today:
                L.warn(where, f"past its expiry ({expires}) — mark `expired`, or update and extend")
            elif not expires:
                L.info(where, "in-flight handoff has no `expires:` date")
            if last and (today - last).days > args.stale_days and "conversation" in tags_of(fm):
                L.info(where, f"open conversation, quiet for {(today - last).days} days — mention it at a natural opening, or park it")
            elif last and (today - last).days > args.stale_days:
                L.warn(where, f"untouched for {(today - last).days} days — still in flight? park it or update it")
            secs = headings(body)
            missing = [s for s in HANDOFF_SECTIONS if s not in secs]
            if missing:
                L.info(where, f"handoff body missing recommended section(s): {', '.join(missing)}")
        elif status == "resolved":
            if last and (today - last).days > args.resolved_days:
                L.warn(where, f"resolved {(today - last).days} days ago — deprecate it")
        elif status == "parked" and expires:
            L.info(where, "parked handoffs do not expire — drop `expires:`")
    return t


def check_index(root, records, L):
    idx = root / "MEMORY.md"
    if not idx.exists():
        return
    rest, focus = split_focus(idx.read_text(errors="replace"))
    linked = set()
    # A focus row points at a memory but doesn't list it, so its links are
    # checked without counting as index entries.
    for m, lists in [(m, True) for m in LINK_RE.finditer(rest)] + \
                    [(m, False) for m in LINK_RE.finditer("\n".join(focus))]:
        target = m.group(1)
        if "://" in target or target.startswith("mailto:"):
            continue
        p = (idx.parent / target).resolve()
        try:
            rel = p.relative_to(root.resolve())
        except ValueError:
            L.info("MEMORY.md", f"link leaves the store: {target}")
            continue
        if not p.exists():
            L.error("MEMORY.md", f"link target does not exist: {target}")
        elif lists:
            linked.add(str(rel))
    for rel, t, status, _ in records:
        if t in (None, "journal"):
            continue
        if status in {"deprecated", "expired", "superseded"}:
            continue
        if str(rel) not in linked:
            L.warn(str(rel), "not listed in MEMORY.md")


def check_focus(root, records, L):
    """The focus table, if the index has one: every name in use, none ambiguous."""
    idx = root / "MEMORY.md"
    if not idx.exists():
        return
    rows = focus_rows(split_focus(idx.read_text(errors="replace"))[1])
    if not rows:
        return
    if len(rows) > MAX_FOCUSES:
        L.info("MEMORY.md", f"{len(rows)} focuses — the spec suggests around ten")
    tagged = {str(rel): tags for rel, t, _, tags in records if t}
    used = set().union(*tagged.values()) if tagged else set()
    owner = {}
    for name, also, start in rows:
        if name not in used:
            L.warn("MEMORY.md", f"focus `{name}` matches nothing — no memory has that tag")
        elif start:
            rel = os.path.normpath(start)
            if rel in tagged and name not in tagged[rel]:
                L.warn("MEMORY.md", f"focus `{name}` starts with {start}, which isn't tagged `{name}`")
        for word in {w.lower() for w in [name, *also]}:
            if owner.setdefault(word, name) != name:
                L.warn("MEMORY.md", f"`{word}` belongs to two focuses, `{owner[word]}` and `{name}`")
    names = {name for name, _, _ in rows}
    for rel, t, status, tags in records:
        if t == "handoff" and status in {"active", "partial", "parked"} \
                and not tags & names and "conversation" not in tags:
            L.info(str(rel), "belongs to no focus — tag it with one, or leave it to load by its index entry")


def journal_entries(root):
    """[(date, name, words)] for the journal, oldest first."""
    out = []
    for p in sorted((root / "journal").glob("*.md")):
        fm, body = frontmatter(p.read_text(errors="replace"))
        d = to_date((fm or {}).get("created"))
        if d:
            out.append((d, p.name, len(body.split())))
    # By stem: "2026-04-05-2" follows "2026-04-05", but with ".md" on it wouldn't.
    return sorted(out, key=lambda e: (e[0], Path(e[1]).stem))


def check_journal(root, L, today, args):
    entries = journal_entries(root)
    if not entries:
        return
    _, name, words = entries[-1]
    if words > args.journal_words:
        L.warn(f"journal/{name}", f"{words} words, and it loads at every start — aim for about 300; is it more than one sitting?")
    long = [e for e in entries[:-1] if e[2] > args.journal_words]
    if long:
        top = max(long, key=lambda e: e[2])
        L.info("journal/", f"{len(long)} older entr{'ies' if len(long) != 1 else 'y'} over {args.journal_words} words (longest: {top[1]}, {top[2]})")

    idx = root / "MEMORY.md"
    m = LAST_LOOK_RE.search(idx.read_text(errors="replace")) if idx.exists() else None
    look = to_date(m.group(1)) if m else None
    if look is None:
        if len(entries) >= args.look_entries:
            L.info("journal/", f"{len(entries)} entries and no look back on record — after one, note `Last look: YYYY-MM-DD` in MEMORY.md")
        return
    since = [e for e in entries if e[0] > look]
    if since and (len(since) >= args.look_entries or (today - look).days > args.look_days):
        L.warn("journal/", f"a look back is due — {len(since)} entr{'ies' if len(since) != 1 else 'y'} since {look}; which lessons still matter?")


def check_git(root, L):
    if not (root / ".git").exists():
        return
    def git(*a):
        r = subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
        return r.returncode, r.stdout.strip()
    rc, out = git("status", "--porcelain")
    if rc == 0 and out:
        n = len(out.splitlines())
        L.warn("git", f"{n} uncommitted change{'s' if n != 1 else ''} — the audit trail lives in commits")
    rc, out = git("rev-list", "--count", "@{u}..HEAD")
    if rc == 0 and out.isdigit() and int(out) > 0:
        L.warn("git", f"{out} commit{'s' if out != '1' else ''} not pushed to the remote")


def newest_dated(dirpath, key_field="created"):
    """Newest date among files in a directory, from frontmatter or a YYYY-MM-DD filename prefix."""
    best = None
    if not dirpath.exists():
        return None
    for p in dirpath.glob("*.md"):
        fm, _ = frontmatter(p.read_text(errors="replace"))
        d = to_date((fm or {}).get(key_field)) or to_date((fm or {}).get("date"))
        if not d:
            m = re.search(r"(\d{4}-\d{2}-\d{2})", p.name)
            d = to_date(m.group(1)) if m else None
        if d and (best is None or d > best):
            best = d
    return best


def check_cadence(root, L, today, args):
    a = root / "assessment"
    if a.exists():
        d = newest_dated(a)
        if d is None:
            L.info("assessment/", "directory exists but no dated snapshot found")
        elif (today - d).days > args.assessment_days:
            L.warn("assessment/", f"latest snapshot is {(today - d).days} days old ({d}) — one is due")
    j = root / "journal"
    if j.exists():
        d = newest_dated(j)
        if d and (today - d).days > args.journal_days:
            L.info("journal/", f"latest entry is {(today - d).days} days old ({d})")


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="Lint a More Protocol memory store.")
    ap.add_argument("store", nargs="?", default=os.environ.get("MORE_PATH"),
                    help="path to the store (default: $MORE_PATH)")
    ap.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    ap.add_argument("--stale-days", type=int, default=45, help="in-flight handoff untouched this long is stale (45)")
    ap.add_argument("--resolved-days", type=int, default=14, help="resolved handoff older than this should be deprecated (14)")
    ap.add_argument("--assessment-days", type=int, default=45, help="warn when the latest assessment is older than this (45)")
    ap.add_argument("--journal-days", type=int, default=30, help="note when the latest journal entry is older than this (30)")
    ap.add_argument("--entry-chars", type=int, default=300, help="index entry longer than this is flagged (300)")
    ap.add_argument("--journal-words", type=int, default=300, help="journal entry longer than this is flagged (300)")
    ap.add_argument("--look-entries", type=int, default=10, help="a look back is due after this many new journal entries (10)")
    ap.add_argument("--look-days", type=int, default=45, help="a look back is due after this many days, if there are new entries (45)")
    ap.add_argument("--quiet", action="store_true", help="hide INFO items")
    args = ap.parse_args()

    if not args.store:
        sys.exit("no store given and $MORE_PATH is not set")
    root = Path(args.store).expanduser()
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")

    today = date.today()
    L = Lint()
    check_root(root, L, args)

    ids, records = {}, []
    for p, rel in walk(root):
        if len(rel.parts) == 1 and rel.name in ROOT_NON_MEMORY:
            continue
        fm, body = frontmatter(p.read_text(errors="replace"))
        if fm is None:
            L.info(str(rel), "no frontmatter — outside the spec (fine for narrative or procedural files)")
            records.append((rel, None, None, set()))
            continue
        t = check_memory(rel, fm, body, L, today, args, ids)
        records.append((rel, t, fm.get("status"), tags_of(fm)))
    for d in sorted(getattr(walk, "nested", set())):
        L.info(str(d) + "/", "nested store or repository — skipped")

    check_index(root, records, L)
    check_focus(root, records, L)
    check_journal(root, L, today, args)
    check_git(root, L)
    check_cadence(root, L, today, args)

    print(f"more-lint  {root}   (spec v{SPEC_VERSION}, {today})\n")
    order = {"ERROR": 0, "WARN": 1, "INFO": 2}
    shown = [i for i in L.items if not (args.quiet and i[0] == "INFO")]
    for level, where, msg in sorted(shown, key=lambda i: (order[i[0]], i[1])):
        print(f"  {level:<5}  {where:<44}  {msg}")
    e, w, i = L.count("ERROR"), L.count("WARN"), L.count("INFO")
    print(f"\n  {e} error{'s' if e != 1 else ''}, {w} warning{'s' if w != 1 else ''}, {i} info")
    sys.exit(1 if e or (args.strict and w) else 0)


if __name__ == "__main__":
    main()
