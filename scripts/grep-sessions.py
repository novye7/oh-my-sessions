#!/usr/bin/env python3
"""oh-my-sessions — locate & read Codex / Claude / ZCode / Command Code session history.

Read-only. Subcommands: list | find | show | grep | task
Produces noise-stripped, size-guarded transcripts instead of dumping raw jsonl.
"""
import argparse
import datetime
import glob
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

HOME = Path.home()
CLAUDE_DIR = HOME / ".claude" / "projects"
CODEX_DIR = HOME / ".codex" / "sessions"
CMDC_DIR = HOME / ".commandcode" / "projects"
ZCODE_DB = HOME / ".zcode" / "cli" / "db" / "db.sqlite"

KNOWN_TOOLS = ("claude", "codex", "cmd", "zcode")
TOOL_ALIASES = {"commandcode": "cmd", "command-code": "cmd", "command": "cmd"}
TOOL_CHOICES = sorted(set(KNOWN_TOOLS) | set(TOOL_ALIASES))

GUARD_BYTES = 60_000
GUARD_LINES = 400
OUTPUT_CAP = 800        # per-tool-output chars kept at parse time (raw mode shows these)
TITLE_CAP = 80
ARG_CAP = 80
REASON_CAP = 200
LIST_SCAN_LINES = 250   # lines scanned per file when extracting a title for `list`

# harness / system wrappers that are not real user intent
NOISE_PREFIXES = ("<environment_context", "<session-context", "<permissions instructions",
                  "<persisted-output", "<workflow-state", "<system-reminder", "<first-reply",
                  "<turn_aborted", "<thread_rolled_back",
                  "<command-message", "<command-name",
                  "The TodoWrite tool hasn't been used")
NOISE_MARKERS = ("# AGENTS.md instructions", "# CLAUDE.md", "<INSTRUCTIONS>")


# ----------------------------- helpers -----------------------------

def safe_json(line):
    try:
        return json.loads(line)
    except Exception:
        return None


def truncate(s, n):
    if s is None:
        return ""
    s = str(s).strip().replace("\r", "")
    if len(s) <= n:
        return s
    return s[:n - 1].rstrip() + "…"


def is_noise_user_text(s):
    s = s.strip()
    if not s:
        return True
    if any(s.startswith(p) for p in NOISE_PREFIXES):
        return True
    if any(m in s[:80] for m in NOISE_MARKERS):
        return True
    return False


def text_from_parts(parts):
    """Join all text-like fragments from a Claude/Codex content list."""
    out = []
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return ""
    for p in parts:
        if isinstance(p, dict):
            t = p.get("text")
            if t is None:
                t = p.get("content")
            if isinstance(t, str):
                out.append(t)
            elif isinstance(t, list):
                out.append(text_from_parts(t))
        elif isinstance(p, str):
            out.append(p)
    return "\n".join(x for x in out if x)


def brief_tool_arg(name, raw):
    """Terse one-line description of a tool call's argument."""
    name = name or "?"
    d = None
    if isinstance(raw, dict):
        d = raw
    elif isinstance(raw, str):
        # apply_patch ships a patch string — surface the file targets
        if name == "apply_patch":
            hits = re.findall(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", raw, re.M)
            if hits:
                seen = []
                for h in hits:
                    if h not in seen:
                        seen.append(h)
                return truncate(", ".join(seen), ARG_CAP)
        try:
            d = json.loads(raw)
        except Exception:
            return truncate(raw, ARG_CAP)
    if isinstance(d, dict):
        if name in ("apply_patch",) and "input" in d:
            return brief_tool_arg(name, d["input"])
        for k in ("cmd", "command"):
            if name in ("exec_command", "shell", "Bash", "local_shell_call") and k in d:
                v = d[k]
                if isinstance(v, list):
                    v = " ".join(str(x) for x in v)
                return truncate(v, ARG_CAP)
        for k in ("file_path", "path", "pattern", "query", "url", "note", "command", "cmd"):
            if k in d and d[k]:
                v = d[k]
                if isinstance(v, (list, dict)):
                    v = json.dumps(v, ensure_ascii=False)
                return truncate(v, ARG_CAP)
    if isinstance(raw, str):
        return truncate(raw, ARG_CAP)
    return ""


def norm_id(s):
    """Strip tool prefix / extension from a session id hint."""
    s = s.strip()
    for pre in ("codex_", "claude_"):
        if s.startswith(pre):
            s = s[len(pre):]
    return s.replace(".jsonl", "")


def norm_tool(t):
    """Canonicalize a tool name (aliases → cmd)."""
    return TOOL_ALIASES.get(t, t) if t else t


def ms_to_iso(ms):
    """Epoch milliseconds → local ISO string (zcode stores ms epochs)."""
    try:
        return datetime.datetime.fromtimestamp(ms / 1000).isoformat(timespec="seconds")
    except Exception:
        return ""


def ts_short(ts):
    if not ts:
        return ""
    # Display the date, hour and minute as recorded in the source.
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", str(ts))
    return f"{m.group(1)} {m.group(2)}" if m else str(ts)[:16]


# ----------------------------- discovery -----------------------------

def claude_files(project=None):
    base = CLAUDE_DIR
    if project:
        base = CLAUDE_DIR / project
    if not base.exists():
        return []
    return sorted(glob.glob(str(base / "*" / "*.jsonl")) + glob.glob(str(base / "*.jsonl")),
                  key=os.path.getmtime, reverse=True)


def codex_files():
    if not CODEX_DIR.exists():
        return []
    return sorted(glob.glob(str(CODEX_DIR / "**" / "*.jsonl"), recursive=True),
                  key=os.path.getmtime, reverse=True)


def cmdc_files(project=None):
    base = CMDC_DIR
    if project:
        base = CMDC_DIR / project
    if not base.exists():
        return []
    files = [p for p in glob.glob(str(base / "*" / "*.jsonl")) + glob.glob(str(base / "*.jsonl"))
             if "checkpoints" not in os.path.basename(p)]
    return sorted(files, key=os.path.getmtime, reverse=True)


def zcode_connect():
    """Read-only connection to the zcode sqlite store; None if unusable."""
    if not ZCODE_DB.exists():
        return None
    try:
        return sqlite3.connect(f"file:{ZCODE_DB}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return None


def zcode_sessions(project=None):
    """Session records from the zcode sqlite db (subagent sidechains skipped)."""
    con = zcode_connect()
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT id, title, directory, project_id, time_updated, time_created"
            " FROM session WHERE task_type != 'subagent_child'"
            " ORDER BY time_updated DESC").fetchall()
    except sqlite3.Error as e:
        print(f"(zcode store unreadable: {e})", file=sys.stderr)
        return []
    finally:
        con.close()
    recs = [{"tool": "zcode", "id": r[0], "title": r[1] or "", "cwd": r[2],
             "project_id": r[3] or "", "mtime": r[4] / 1000} for r in rows]
    if project:
        pl = project.lower()
        recs = [r for r in recs if pl in r["project_id"].lower()]
    return recs


def session_records(tool=None, project=None):
    """Unified discovery across stores → list of {tool, path|id, mtime, ...}."""
    tool = norm_tool(tool)
    recs = []

    def add_files(t, paths):
        for p in paths:
            try:
                recs.append({"tool": t, "path": p, "mtime": os.path.getmtime(p)})
            except OSError:
                continue

    if tool in (None, "claude"):
        add_files("claude", claude_files(project))
    if tool in (None, "codex"):
        add_files("codex", codex_files())
    if tool in (None, "cmd"):
        add_files("cmd", cmdc_files(project))
    if tool in (None, "zcode"):
        recs.extend(zcode_sessions(project))
    recs.sort(key=lambda r: r["mtime"], reverse=True)
    return recs


def rec_id(rec):
    """Best id string for a record (uuid from filename for codex rollouts)."""
    if rec.get("id"):
        return rec["id"]
    stem = Path(rec["path"]).stem
    if rec["tool"] == "codex":
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", stem)
        if m:
            return m.group(1)
    return stem


def rec_locator(rec):
    """Human-facing locator: file path, or db ref for zcode."""
    if rec.get("path"):
        return rec["path"]
    return f"{ZCODE_DB}  (session {rec['id']})"


def match_id(rec, hint):
    hint = norm_id(hint)
    hay = f"{rec_id(rec)} {os.path.basename(rec.get('path', ''))}".lower()
    return hint.lower() in hay


def read_codex_meta(path):
    """First session_meta: id/cwd/model (skips base_instructions)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                o = safe_json(line)
                if not o:
                    continue
                if o.get("type") == "session_meta":
                    p = o.get("payload") or {}
                    return {"id": p.get("id", ""), "cwd": p.get("cwd", ""),
                            "model": p.get("model_provider", "") or p.get("model", ""),
                            "cli": p.get("cli_version", "")}
                # meta is always first; don't scan whole file
                if o.get("type") in ("response_item", "event_msg"):
                    break
    except Exception:
        pass
    return {"id": "", "cwd": "", "model": "", "cli": ""}


def claude_id_from_path(path):
    return Path(path).stem


# ----------------------------- parsing → items -----------------------------
# item kinds: meta | msg | tool | output | reasoning

def parse_claude(path, with_sidechains=False):
    items = []
    meta = {"id": claude_id_from_path(path), "cwd": "", "git": "", "model": ""}
    first = True
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            o = safe_json(line)
            if not o:
                continue
            if first and o.get("cwd"):
                meta["cwd"] = o.get("cwd", "")
                meta["git"] = o.get("gitBranch", "")
                first = False
            if o.get("isSidechain") and not with_sidechains:
                continue
            t = o.get("type")
            ts = o.get("timestamp")
            if t == "user":
                c = (o.get("message") or {}).get("content")
                if isinstance(c, str):
                    items.append({"kind": "msg", "role": "user", "ts": ts, "text": c})
                elif isinstance(c, list):
                    for p in c:
                        if not isinstance(p, dict):
                            continue
                        pt = p.get("type")
                        if pt == "text":
                            items.append({"kind": "msg", "role": "user", "ts": ts,
                                          "text": p.get("text", "")})
                        elif pt == "tool_result":
                            rc = p.get("content")
                            txt = rc if isinstance(rc, str) else text_from_parts(rc or [])
                            items.append({"kind": "output", "ts": ts,
                                          "out": truncate(txt, OUTPUT_CAP)})
            elif t == "assistant":
                c = (o.get("message") or {}).get("content")
                if isinstance(c, str):
                    items.append({"kind": "msg", "role": "assistant", "ts": ts, "text": c})
                elif isinstance(c, list):
                    for p in c:
                        if not isinstance(p, dict):
                            continue
                        pt = p.get("type")
                        if pt == "text":
                            items.append({"kind": "msg", "role": "assistant", "ts": ts,
                                          "text": p.get("text", "")})
                        elif pt == "tool_use":
                            items.append({"kind": "tool", "ts": ts,
                                          "name": p.get("name", "?"),
                                          "arg": brief_tool_arg(p.get("name"), p.get("input", {}))})
                        elif pt == "thinking":
                            items.append({"kind": "reasoning", "ts": ts,
                                          "summary": truncate(p.get("thinking", ""), REASON_CAP)})
            elif t == "summary":
                items.append({"kind": "reasoning", "ts": ts,
                              "summary": "[context compacted] " + truncate(o.get("summary", ""), REASON_CAP)})
    return meta, items


def parse_codex(path):
    items = []
    meta = read_codex_meta(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            o = safe_json(line)
            if not o:
                continue
            if o.get("type") != "response_item":
                continue
            p = o.get("payload") or {}
            pt = p.get("type")
            ts = o.get("timestamp") or p.get("timestamp")
            if pt == "message":
                role = p.get("role")
                if role not in ("user", "assistant"):
                    continue
                text = text_from_parts(p.get("content") or [])
                if role == "user" and is_noise_user_text(text):
                    continue
                items.append({"kind": "msg", "role": role, "ts": ts, "text": text})
            elif pt == "reasoning":
                summ = p.get("summary") or []
                s = ""
                if isinstance(summ, list):
                    s = " ".join(x.get("text") or x.get("summary") or ""
                                 for x in summ if isinstance(x, dict))
                if s.strip():
                    items.append({"kind": "reasoning", "ts": ts,
                                  "summary": truncate(s, REASON_CAP)})
            elif pt in ("function_call", "custom_tool_call"):
                nm = p.get("name", "?")
                raw = p.get("arguments") if pt == "function_call" else p.get("input")
                items.append({"kind": "tool", "ts": ts, "name": nm,
                              "arg": brief_tool_arg(nm, raw)})
            elif pt in ("function_call_output", "custom_tool_call_output"):
                items.append({"kind": "output", "ts": ts,
                              "out": truncate(p.get("output", ""), OUTPUT_CAP)})
            elif pt == "local_shell_call":
                a = p.get("action") or {}
                items.append({"kind": "tool", "ts": ts, "name": "shell",
                              "arg": truncate(a.get("command", ""), ARG_CAP)})
            elif pt == "web_search_call":
                a = p.get("action") or {}
                items.append({"kind": "tool", "ts": ts, "name": "web_search",
                              "arg": truncate(a.get("url") or a.get("query") or "", ARG_CAP)})
            elif pt == "tool_search_call":
                a = p.get("arguments") or {}
                items.append({"kind": "tool", "ts": ts, "name": "tool_search",
                              "arg": truncate(a.get("query", ""), ARG_CAP)})
    return meta, items


def parse_cmdc(path):
    """Command Code jsonl: wrapped messages tagged by meta.source (user/model/tool)."""
    meta = {"id": Path(path).stem, "cwd": "", "git": "", "model": ""}
    items = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            o = safe_json(line)
            if not o:
                continue
            t = o.get("type")
            if t == "session":
                meta["cwd"] = o.get("cwd", "")
                continue
            if t != "message":
                continue
            m = o.get("message") or {}
            src = (m.get("meta") or {}).get("source") or m.get("role")
            ts = o.get("timestamp")
            if not meta.get("model") and o.get("model"):
                meta["model"] = o["model"]
            for p in m.get("content") or []:
                if not isinstance(p, dict):
                    continue
                pt = p.get("type")
                if pt == "text":
                    txt = p.get("text") or ""
                    if src == "user":
                        if is_noise_user_text(txt):
                            continue
                        items.append({"kind": "msg", "role": "user", "ts": ts, "text": txt})
                    else:
                        items.append({"kind": "msg", "role": "assistant", "ts": ts, "text": txt})
                elif pt == "thinking":
                    s = p.get("thinking") or ""
                    if s.strip():
                        items.append({"kind": "reasoning", "ts": ts,
                                      "summary": truncate(s, REASON_CAP)})
                elif pt == "tool_use":
                    nm = p.get("name", "?")
                    items.append({"kind": "tool", "ts": ts, "name": nm,
                                  "arg": brief_tool_arg(nm, p.get("input", {}))})
                elif pt == "tool_result":
                    rc = p.get("content")
                    txt = rc if isinstance(rc, str) else text_from_parts(rc or [])
                    items.append({"kind": "output", "ts": ts, "out": truncate(txt, OUTPUT_CAP)})
    return meta, items


ZCODE_DUP_WINDOW_MS = 5 * 60 * 1000  # zcode re-persists the user message every step


def parse_zcode(sid):
    """ZCode sqlite store: parts joined to messages, ordered by sequence."""
    meta = {"id": sid, "cwd": "", "git": "", "model": "", "title": ""}
    items = []
    con = zcode_connect()
    if con is None:
        raise FileNotFoundError(f"zcode store not found: {ZCODE_DB}")
    try:
        row = con.execute("SELECT directory, title FROM session WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise FileNotFoundError(f"no zcode session matching '{sid}'")
        meta["cwd"] = row[0] or ""
        meta["title"] = row[1] or ""
        rows = con.execute(
            "SELECT json_extract(m.data,'$.role'), json_extract(m.data,'$.time.created'),"
            " json_extract(m.data,'$.modelId'), p.data"
            " FROM part p JOIN message m ON p.message_id = m.id"
            " WHERE p.session_id = ?"
            " ORDER BY m.sequence, p.sequence, p.time_created", (sid,)).fetchall()
        last_user = ("", 0)
        for role, created_ms, model_id, pdata in rows:
            p = safe_json(pdata)
            if not p:
                continue
            if model_id and not meta["model"]:
                meta["model"] = model_id
            ts = ms_to_iso(created_ms)
            pt = p.get("type")
            if pt == "text":
                txt = p.get("text") or ""
                if role == "user":
                    if is_noise_user_text(txt):
                        continue
                    dup = (txt == last_user[0] and created_ms
                           and created_ms - last_user[1] <= ZCODE_DUP_WINDOW_MS)
                    last_user = (txt, created_ms)
                    if dup:
                        continue
                    items.append({"kind": "msg", "role": "user", "ts": ts, "text": txt})
                else:
                    items.append({"kind": "msg", "role": "assistant", "ts": ts, "text": txt})
            elif pt == "reasoning":
                s = p.get("text") or ""
                if s.strip():
                    items.append({"kind": "reasoning", "ts": ts,
                                  "summary": truncate(s, REASON_CAP)})
            elif pt == "tool":
                st = p.get("state") or {}
                nm = p.get("tool", "?")
                items.append({"kind": "tool", "ts": ts, "name": nm,
                              "arg": brief_tool_arg(nm, st.get("input"))})
                out = st.get("output")
                if out:
                    items.append({"kind": "output", "ts": ts,
                                  "out": truncate(str(out), OUTPUT_CAP)})
            # step-start / step-finish / unknown part types → skip
    finally:
        con.close()
    return meta, items


def parse_record(rec):
    """Dispatch a session record to its parser → ((meta, items), tool)."""
    tool = rec["tool"]
    if tool == "zcode":
        return parse_zcode(rec["id"]), "zcode"
    path = rec["path"]
    if tool == "codex":
        return parse_codex(path), "codex"
    if tool == "cmd":
        return parse_cmdc(path), "cmd"
    return parse_claude(path), "claude"


# ----------------------------- turns & titles -----------------------------

def group_turns(items):
    """Group items into turns; a turn starts at each user message."""
    turns = []
    cur = None
    pre = []
    for it in items:
        if it["kind"] == "meta":
            continue
        if it["kind"] == "msg" and it["role"] == "user":
            if cur is not None:
                turns.append(cur)
            cur = [it]
        else:
            (cur if cur is not None else pre).append(it)
    if cur is not None:
        turns.append(cur)
    return pre, turns


def first_substantive_user_text(items, scan_limit=LIST_SCAN_LINES):
    """First real user instruction — skip env/hook/AGENTS.md wrappers."""
    n = 0
    for it in items:
        if it.get("kind") != "msg" or it.get("role") != "user":
            continue
        n += 1
        if n > scan_limit:
            break
        txt = it.get("text", "")
        if is_noise_user_text(txt):
            continue
        # skip near-empty / single-word resume markers
        if len(txt.strip()) < 2:
            continue
        return truncate(txt.replace("\n", " "), TITLE_CAP)
    return ""


def title_for_claude(path):
    try:
        _, items = parse_claude(path)
        return first_substantive_user_text(items)
    except Exception:
        return ""


def title_for_codex(path):
    # cheap: only scan until first real user msg
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                o = safe_json(line)
                if not o or o.get("type") != "response_item":
                    continue
                p = o.get("payload") or {}
                if p.get("type") == "message" and p.get("role") == "user":
                    txt = text_from_parts(p.get("content") or [])
                    if is_noise_user_text(txt) or len(txt.strip()) < 2:
                        continue
                    return truncate(txt.replace("\n", " "), TITLE_CAP)
    except Exception:
        pass
    return ""


def title_for_cmdc(path):
    # Command Code keeps a generated title next to the transcript in <id>.meta.json
    try:
        m = json.loads(Path(path).with_suffix(".meta.json").read_text(encoding="utf-8"))
        t = (m.get("title") or "").strip()
        if t:
            return truncate(t.replace("\n", " "), TITLE_CAP)
    except Exception:
        pass
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                o = safe_json(line)
                if not o or o.get("type") != "message":
                    continue
                m = o.get("message") or {}
                if (m.get("meta") or {}).get("source") != "user":
                    continue
                for p in m.get("content") or []:
                    if isinstance(p, dict) and p.get("type") == "text":
                        txt = p.get("text") or ""
                        if not is_noise_user_text(txt) and len(txt.strip()) >= 2:
                            return truncate(txt.replace("\n", " "), TITLE_CAP)
    except Exception:
        pass
    return ""


# ----------------------------- rendering -----------------------------

def render_header(meta, tool, shown, total, span):
    sid = meta.get("id", "")
    line = f"═══ {tool} session {sid or '(no id)'} ═══"
    sub = []
    if meta.get("cwd"):
        sub.append(f"cwd: {meta['cwd']}")
    if meta.get("git"):
        sub.append(f"git: {meta['git']}")
    if meta.get("model"):
        sub.append(f"model: {meta['model']}")
    if shown == total:
        sub.append(f"turns: {shown}")
    else:
        sub.append(f"turns: {shown} of {total}")
    if span:
        sub.append(f"span: {span}")
    return line + "\n" + " · ".join(sub) + "\n"


def render_items(items, include_tools, include_reasoning, include_outputs):
    lines = []
    last_role = None
    for it in items:
        k = it["kind"]
        if k == "msg":
            role = "user" if it["role"] == "user" else "assistant"
            if role != last_role:
                ts = ts_short(it.get("ts"))
                lines.append(f"\n### {role} · {ts}".rstrip())
                last_role = role
            for ln in it.get("text", "").split("\n"):
                lines.append(ln if ln else "")
        elif k == "tool" and include_tools:
            lines.append(f"  > tool: {it['name']}" + (f" — {it['arg']}" if it.get("arg") else ""))
        elif k == "reasoning" and include_reasoning:
            if it.get("summary"):
                lines.append(f"  > thought: {it['summary']}")
        elif k == "output" and include_outputs:
            if it.get("out"):
                lines.append(f"  > out: {it['out']}")
    return "\n".join(lines)


def render_outline(turns):
    lines = []
    for i, turn in enumerate(turns, 1):
        user_text = next((it["text"] for it in turn
                          if it["kind"] == "msg" and it["role"] == "user"), "")
        title = truncate(user_text.replace("\n", " "), TITLE_CAP) or "(empty)"
        ts = ts_short(next((it.get("ts") for it in turn if it.get("ts")), ""))
        n_tools = sum(1 for it in turn if it["kind"] == "tool")
        lines.append(f"{i:>3}. [{ts}] {title}" + (f"  ({n_tools} tools)" if n_tools else ""))
    return "\n".join(lines)


def enforce_guard(text):
    encoded = text.encode("utf-8")
    if len(encoded) + 1 <= GUARD_BYTES and text.count("\n") + 1 <= GUARD_LINES:
        return text
    notice = "\n[… output truncated. Narrow with --tail, --range or --grep. …]\n"
    byte_budget = (GUARD_BYTES - len(notice.encode("utf-8")) - 1) // 2
    line_budget = (GUARD_LINES - 1) // 2
    head = encoded[:byte_budget].decode("utf-8", errors="ignore")
    tail = encoded[-byte_budget:].decode("utf-8", errors="ignore")
    head_lines = head.split("\n")[:line_budget]
    tail_lines = tail.split("\n")[-line_budget:]
    return "\n".join(head_lines) + notice + "\n".join(tail_lines)


# ----------------------------- filters -----------------------------

def filter_turns(turns, tail, rng, grep_pat, context):
    if grep_pat:
        pat = re.compile(re.escape(grep_pat), re.I)
        matched = set()
        for i, turn in enumerate(turns):
            hay = " ".join(it.get("text", "") for it in turn if it["kind"] == "msg")
            if pat.search(hay):
                for j in range(max(0, i - context), min(len(turns), i + context + 1)):
                    matched.add(j)
        turns = [turns[i] for i in sorted(matched)]
    if rng:
        m = re.match(r"^(\d+):(\d+)$", rng)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            turns = turns[a - 1:b]
    if tail:
        turns = turns[-tail:]
    return turns


# ----------------------------- subcommands -----------------------------

def cmd_list(args):
    recs = session_records(args.tool, args.project)
    if args.limit:
        recs = recs[:args.limit]
    if not recs:
        print("(no sessions found)", file=sys.stderr)
        return 1
    for rec in recs:
        tool = rec["tool"]
        mtime = ts_short(datetime.datetime.fromtimestamp(rec["mtime"]).isoformat())
        if tool == "claude":
            title = title_for_claude(rec["path"])
        elif tool == "codex":
            title = title_for_codex(rec["path"])
        elif tool == "cmd":
            title = title_for_cmdc(rec["path"])
        else:  # zcode — generated title straight from the db
            title = truncate(rec.get("title", "").replace("\n", " "), TITLE_CAP)
            if not title:
                try:
                    _, items = parse_zcode(rec["id"])
                    title = first_substantive_user_text(items)
                except Exception:
                    title = ""
        print(f"{tool:6} {rec_id(rec)[:18]:18} {mtime:16} {title}")
    return 0


def resolve(args_id, tool):
    """Return session records matching the id hint."""
    return [r for r in session_records(norm_tool(tool)) if match_id(r, args_id)]


def cmd_find(args):
    hits = resolve(args.id, args.tool)
    if not hits:
        print(f"(no session matching '{args.id}')", file=sys.stderr)
        return 1
    for rec in hits:
        print(f"{rec['tool']}  {rec_locator(rec)}")
        extra = f"     id={rec_id(rec)}"
        cwd = rec.get("cwd", "")
        if not cwd and rec["tool"] == "cmd":
            try:
                with open(rec["path"], encoding="utf-8", errors="replace") as f:
                    o = safe_json(f.readline())
                cwd = (o or {}).get("cwd", "")
            except Exception:
                pass
        if cwd:
            extra += f"  cwd={cwd}"
        print(extra)
    return 0


def cmd_show(args):
    hits = resolve(args.id, args.tool)
    if not hits:
        print(f"(no session matching '{args.id}')", file=sys.stderr)
        return 1
    if len(hits) > 1:
        print(f"'{args.id}' is ambiguous — multiple matches:", file=sys.stderr)
        for rec in hits:
            print(f"  {rec['tool']}  {rec_locator(rec)}", file=sys.stderr)
        print("Pass a longer id prefix or --tool to disambiguate.", file=sys.stderr)
        return 2
    (meta, items), detected = parse_record(hits[0])

    # mode → flags
    if args.outline:
        include_tools = include_reasoning = include_outputs = False
    elif args.pure:
        include_tools = include_reasoning = include_outputs = False
    elif args.raw:
        include_tools = include_reasoning = include_outputs = True
    else:  # skeleton (default), but --grep alone wants pure dialogue
        if args.grep:
            include_tools = include_reasoning = include_outputs = False
        else:
            include_tools = include_reasoning = True
            include_outputs = False
    if args.with_tools:
        include_tools = True
    if args.with_reasoning:
        include_reasoning = True

    pre, turns = group_turns(items)
    total = len(turns)
    turns = filter_turns(turns, args.tail, args.range, args.grep, args.context)

    # span
    ts_list = [it.get("ts") for it in items if it.get("ts")]
    span = f"{ts_short(min(ts_list))} → {ts_short(max(ts_list))}" if ts_list else ""

    out = render_header(meta, detected, len(turns), total, span)
    if args.outline:
        out += "\n" + render_outline(turns)
    else:
        body = []
        if pre and not args.outline:
            body.append(render_items(pre, include_tools, include_reasoning, include_outputs))
        for turn in turns:
            body.append(render_items(turn, include_tools, include_reasoning, include_outputs))
        out += "\n".join(b for b in body if b.strip())
    print(enforce_guard(out))
    return 0


def cmd_grep(args):
    pat = re.compile(re.escape(args.pattern), re.I)
    candidates = session_records(args.tool)
    found = 0
    for rec in candidates:
        if found >= args.limit:
            break
        try:
            (meta, items), _ = parse_record(rec)
        except Exception:
            continue
        snippets = []
        for it in items:
            if it["kind"] != "msg":
                continue
            txt = it.get("text", "")
            mt = pat.search(txt)
            if mt:
                i = mt.start()
                s = max(0, i - 40)
                snippet = txt[s:i + len(args.pattern) + 40].replace("\n", " ")
                snippets.append(f"  [{it['role']} · {ts_short(it.get('ts'))}] …{snippet}…")
                if len(snippets) >= 3:
                    break
        if snippets:
            found += 1
            sid = meta.get("id") or rec_id(rec)
            cwd = meta.get("cwd", "")
            header = f"\n== {rec['tool']} {sid[:18]} =="
            if cwd:
                header += f"  ({cwd})"
            print(header)
            for s in snippets:
                print(s)
    if found == 0:
        print(f"(no session contains '{args.pattern}')", file=sys.stderr)
        return 1
    return 0


def cmd_task(args):
    trellis = Path(args.trellis).expanduser() if args.trellis else Path.cwd() / ".trellis"
    runtime = trellis / ".runtime" / "sessions"
    task_arg = args.task.strip("/").replace(".trellis/tasks/", "")
    resolved = []
    if runtime.exists():
        for sf in sorted(glob.glob(str(runtime / "*.json"))):
            try:
                rec = json.loads(Path(sf).read_text(encoding="utf-8"))
            except Exception:
                continue
            ct = rec.get("current_task", "")
            if ct and task_arg in ct.replace(".trellis/tasks/", "").strip("/"):
                stem = Path(sf).stem  # <platform>_<uuid>
                if "_" in stem:
                    platform, sid = stem.split("_", 1)
                    resolved.append((platform, sid, rec.get("last_seen_at", "")))
    if resolved:
        resolved.sort(key=lambda r: r[2], reverse=True)  # most recent first
        print(f"Trellis runtime resolved {len(resolved)} session(s) for task '{task_arg}':")
        for platform, sid, seen in resolved:
            print(f"  {platform}_{sid}  (last seen {ts_short(seen)})")
        # show the most recent one; pass through show flags
        platform, sid, _ = resolved[0]
        show_args = argparse.Namespace(
            id=sid, tool=norm_tool(platform) if norm_tool(platform) in KNOWN_TOOLS else None,
            outline=args.outline, pure=args.pure, raw=args.raw,
            with_tools=args.with_tools, with_reasoning=args.with_reasoning,
            tail=args.tail, range=args.range, grep=args.grep, context=args.context)
        return cmd_show(show_args)
    # fallback: heuristic from task.json
    task_json = trellis / "tasks" / task_arg / "task.json"
    hint = task_arg
    if task_json.exists():
        try:
            tj = json.loads(task_json.read_text(encoding="utf-8"))
            hint = tj.get("title") or task_arg
            print(f"⚠ no runtime session record for '{task_arg}'. "
                  f"Heuristic search by title/keywords: {hint}", file=sys.stderr)
        except Exception:
            pass
    else:
        print(f"⚠ task '{task_arg}' not found under {trellis}/tasks; "
              f"heuristic grep for '{hint}'.", file=sys.stderr)
    grep_args = argparse.Namespace(pattern=hint, tool=args.tool, limit=10)
    return cmd_grep(grep_args)


# ----------------------------- argparse -----------------------------

def add_show_flags(p):
    g = p.add_mutually_exclusive_group()
    g.add_argument("--outline", action="store_true", help="structure only: meta + per-turn user line")
    g.add_argument("--pure", action="store_true", help="pure dialogue: text turns only")
    g.add_argument("--raw", action="store_true", help="everything incl. tool outputs (size-guarded)")
    p.add_argument("--with-tools", action="store_true", help="include tool-call markers (raises verbosity)")
    p.add_argument("--with-reasoning", action="store_true", help="include reasoning/thinking one-liners")
    f = p.add_mutually_exclusive_group()
    f.add_argument("--tail", type=int, metavar="N", help="last N turns")
    f.add_argument("--range", metavar="A:B", help="turn range (1-based, inclusive)")
    p.add_argument("--grep", metavar="PAT", help="only turns matching PAT (within this session)")
    p.add_argument("--context", type=int, default=1, help="turns of context around --grep matches (default 1)")


def build_parser():
    ap = argparse.ArgumentParser(prog="grep-sessions.py",
                                 description="Locate & read Codex/Claude/ZCode/Command Code session history (read-only).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="recent sessions, one-line each")
    p_list.add_argument("--tool", choices=TOOL_CHOICES,
                        help="claude | codex | cmd (Command Code) | zcode")
    p_list.add_argument("--project", help="project slug under ~/.claude/projects or"
                          " ~/.commandcode/projects; matches zcode project id")
    p_list.add_argument("--limit", type=int, default=30)
    p_list.set_defaults(func=cmd_list)

    p_find = sub.add_parser("find", help="resolve id/partial-id to a file path")
    p_find.add_argument("id")
    p_find.add_argument("--tool", choices=TOOL_CHOICES)
    p_find.set_defaults(func=cmd_find)

    p_show = sub.add_parser("show", help="read one session as a transcript")
    p_show.add_argument("id")
    p_show.add_argument("--tool", choices=TOOL_CHOICES)
    add_show_flags(p_show)
    p_show.set_defaults(func=cmd_show)

    p_grep = sub.add_parser("grep", help="search a pattern across many sessions")
    p_grep.add_argument("pattern")
    p_grep.add_argument("--tool", choices=TOOL_CHOICES)
    p_grep.add_argument("--limit", type=int, default=10, help="max sessions to report")
    p_grep.set_defaults(func=cmd_grep)

    p_task = sub.add_parser("task", help="resolve a Trellis task to its session, then show")
    p_task.add_argument("task", help="Trellis task name or path")
    p_task.add_argument("--trellis", help="trellis root (default $CWD/.trellis)")
    p_task.add_argument("--tool", choices=TOOL_CHOICES)
    add_show_flags(p_task)
    p_task.set_defaults(func=cmd_task)

    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    args.tool = norm_tool(args.tool)
    try:
        return args.func(args)
    except BrokenPipeError:
        return 0
    except FileNotFoundError as e:
        print(f"(error: {e})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
