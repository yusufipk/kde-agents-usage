#!/usr/bin/env python3
"""Print daily and per-model token totals from local Claude Code, Codex and Gemini logs.

Claude Code writes one JSON line per API response under ~/.claude/projects,
the Codex CLI writes cumulative token counters into ~/.codex/sessions, Gemini
CLI writes session JSON files under ~/.gemini/tmp/*/chats, and T3 Code records
Antigravity Gemini turn totals in ~/.t3/userdata/statev2.sqlite. Append-only
JSONL files are parsed incrementally from the last byte offset; rewritten JSON
sessions and the T3 Code SQLite store are re-read when their size or mtime
changes. Only the last RETENTION_DAYS days are kept.

Output: {generatedAt, scanning, daily: [{date, claude, codex, gemini}] (last 365 days),
pricesAsOf, periods: {"1"|"7"|"30"|"60"|"90"|"365": {claude, codex, gemini,
cost: {claude, codex, gemini}, unpriced: {claude, codex, gemini}, models: [Model]}}}
where a Model is {name, provider, total, input, output, cacheRead, cacheWrite, cost}.
cost is the USD the tokens would cost at API list prices; tokens of models without
a known price are left out of it and counted in unpriced, and such a Model has cost null.
"""

import fcntl
import json
import os
import re
import sqlite3
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone

# The widget runs this with python3 -I, which leaves the script's own
# directory off sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prices  # noqa: E402

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude"), "projects")
CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
CODEX_DIRS = [os.path.join(CODEX_HOME, "sessions"), os.path.join(CODEX_HOME, "archived_sessions")]
GEMINI_DIR = os.path.join(os.environ.get("GEMINI_CLI_HOME") or os.path.join(HOME, ".gemini"), "tmp")
T3_STATE_DB = os.path.join(HOME, ".t3", "userdata", "statev2.sqlite")
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache"), "agents-usage")
CACHE_FILE = os.path.join(CACHE_DIR, "tokens-v5.json")
RETENTION_DAYS = 366
WORKERS = 4



def local_day(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date().isoformat()


def add(contrib, day, model, comps):
    slot = contrib.setdefault(day, {}).setdefault(model, [0] * len(comps))
    for i, v in enumerate(comps):
        slot[i] += v


def read_new_lines(path, offset, wanted):
    """Return (new complete lines for which wanted(line) is true, new offset).

    Streams line by line so a multi-hundred-MB transcript is never held in
    memory; a trailing partial line is left for the next run.
    """
    lines = []
    with open(path, "rb") as f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            if wanted(line):
                lines.append(line)
    return lines, offset


def parse_claude(path, offset):
    """Return ({message id: (day, model, comps)}, new offset)."""
    # Cheap substring test first: most lines are tool output, not responses.
    lines, offset = read_new_lines(path, offset, lambda l: b'"usage"' in l and b'"assistant"' in l)
    records = {}
    for line in lines:
        try:
            d = json.loads(line)
            msg = d["message"]
            usage = msg["usage"]
            model = msg.get("model") or "?"
            if model == "<synthetic>":
                continue
            # A response with several content blocks is written once per block
            # with the same usage, so the message id (+ request id) is the key.
            key = "%s:%s" % (msg.get("id"), d.get("requestId"))
            # Cache writes are priced by TTL. Without the split, assume the
            # API default of 5 minutes.
            write = usage.get("cache_creation_input_tokens") or 0
            write1h = min(write, (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)
            comps = [
                usage.get("input_tokens") or 0,
                usage.get("output_tokens") or 0,
                usage.get("cache_read_input_tokens") or 0,
                write - write1h,
                write1h,
            ]
            # Early lines of a response carry partial output counts; keep the max.
            if key in records:
                comps = [max(a, b) for a, b in zip(records[key][2], comps)]
                records[key] = (records[key][0], records[key][1], comps)
            else:
                records[key] = (local_day(d["timestamp"]), model, comps)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return records, offset


def parse_codex(path, offset, state):
    """Return (contrib, new offset, new state) from Codex token_count events.

    The counters are cumulative per session, so usage is the difference from
    the previous event; repeated events with an unchanged total add nothing.
    """
    lines, offset = read_new_lines(path, offset, lambda l: b'"turn_context"' in l or b'"token_count"' in l)
    model = state.get("model") or "codex"
    prev = state.get("prev")
    contrib = {}
    for line in lines:
        if b'"turn_context"' in line:
            try:
                model = json.loads(line)["payload"].get("model") or model
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            continue
        try:
            d = json.loads(line)
            info = d["payload"].get("info") or {}
            total = info.get("total_token_usage")
            if not total:
                continue
            cur = codex_comps(total)
            # A forked or resumed session starts with the parent's running
            # total, so the first event of a file only counts its own turn.
            delta = [c - p for c, p in zip(cur, prev)] if prev else [-1]
            if any(v < 0 for v in delta):
                # Counter went backwards (new context): count the last turn only.
                delta = codex_comps(info.get("last_token_usage") or {})
            prev = cur
            if sum(delta) > 0:
                add(contrib, local_day(d["timestamp"]), model, delta)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return contrib, offset, {"model": model, "prev": prev}


def codex_comps(u):
    cached = u.get("cached_input_tokens") or 0
    return [
        max(0, (u.get("input_tokens") or 0) - cached),
        u.get("output_tokens") or 0,
        cached,
        u.get("cache_write_input_tokens") or 0,
        0,
    ]


def parse_gemini_session(path):
    """Return contrib from a Gemini CLI session-*.json file."""
    with open(path) as f:
        data = json.load(f)
    contrib = {}
    if not isinstance(data, dict):
        return contrib
    for msg in data.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        t = msg.get("tokens")
        ts = msg.get("timestamp")
        if not isinstance(t, dict) or not isinstance(ts, str):
            continue
        try:
            day = local_day(ts)
        except ValueError:
            continue
        cached = int(t.get("cached") or 0)
        inp = max(0, int(t.get("input") or 0) - cached)
        outp = int(t.get("output") or 0) + int(t.get("thoughts") or 0) + int(t.get("tool") or 0)
        comps = [inp, outp, cached, 0, 0]
        if sum(comps) > 0:
            add(contrib, day, msg.get("model") or "gemini", comps)
    return contrib


def parse_t3_antigravity(path):
    """Return contrib for Gemini/Antigravity turns recorded in T3 Code's statev2.sqlite."""
    contrib = {}
    con = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=2.0)
    try:
        rows = con.execute("""
            SELECT t.completed_at, t.started_at, t.payload_json, r.payload_json
            FROM orchestration_v2_projection_runs r
            JOIN orchestration_v2_projection_provider_turns t
              ON t.thread_id = r.thread_id AND t.ordinal = r.ordinal
            WHERE r.provider = 'antigravity'
        """).fetchall()
    finally:
        con.close()
    for completed_at, started_at, tp, rp in rows:
        try:
            td = json.loads(tp) if tp else {}
            rd = json.loads(rp) if rp else {}
        except ValueError:
            continue
        u = td.get("turnTokenUsage")
        if not isinstance(u, dict):
            continue
        model = (rd.get("modelSelection") or {}).get("model") or "gemini"
        low = model.lower()
        # Claude and Codex models run elsewhere have their own logs; keep Gemini/Antigravity here.
        if low.startswith(("claude", "gpt-", "codex")):
            continue
        ts = completed_at or started_at
        if not isinstance(ts, str):
            continue
        try:
            day = local_day(ts)
        except ValueError:
            continue
        cached = int(u.get("cachedInputTokens") or 0)
        write = int(u.get("cacheCreationTokens") or 0)
        inp = max(0, int(u.get("inputTokens") or 0) - cached - write)
        outp = int(u.get("outputTokens") or 0)
        comps = [inp, outp, cached, write, 0]
        if sum(comps) > 0:
            add(contrib, day, model, comps)
    return contrib


def parse(job):
    kind, path, offset, state = job
    try:
        if kind == "claude":
            records, new_offset = parse_claude(path, offset)
            return path, records, new_offset, None
        if kind == "codex":
            contrib, new_offset, new_state = parse_codex(path, offset, state)
            return path, contrib, new_offset, new_state
        if kind == "gemini_session":
            return path, parse_gemini_session(path), 0, None
        if kind == "t3_antigravity":
            return path, parse_t3_antigravity(path), 0, None
        return path, None, offset, state
    except (OSError, ValueError, sqlite3.Error):
        return path, None, offset, state


def list_files(cutoff_ts):
    found = {}
    for kind, roots in (("claude", [CLAUDE_DIR]), ("codex", CODEX_DIRS)):
        for root in roots:
            for dirpath, _, names in os.walk(root):
                for n in names:
                    if not n.endswith(".jsonl"):
                        continue
                    p = os.path.join(dirpath, n)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_mtime >= cutoff_ts:
                        found[p] = (kind, st.st_size, st.st_mtime)
    if os.path.isdir(GEMINI_DIR):
        for dirpath, _, names in os.walk(GEMINI_DIR):
            if os.path.basename(dirpath) != "chats":
                continue
            for n in names:
                if not (n.startswith("session-") and n.endswith(".json")):
                    continue
                p = os.path.join(dirpath, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_mtime >= cutoff_ts:
                    found[p] = ("gemini_session", st.st_size, st.st_mtime)
    if os.path.isfile(T3_STATE_DB):
        try:
            st = os.stat(T3_STATE_DB)
            size, mtime = st.st_size, st.st_mtime
            try:
                wal = os.stat(T3_STATE_DB + "-wal")
                size += wal.st_size
                mtime = max(mtime, wal.st_mtime)
            except OSError:
                pass
            found[T3_STATE_DB] = ("t3_antigravity", size, mtime)
        except OSError:
            pass
    return found


def load_cache():
    try:
        with open(CACHE_FILE) as f:
            cache = json.load(f)
        if isinstance(cache.get("files"), dict):
            return cache
    except (OSError, ValueError, AttributeError):
        pass
    return {"files": {}}


def write_cache(cache):
    fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cache, f, separators=(",", ":"))
        os.replace(tmp, CACHE_FILE)
    except BaseException:
        os.unlink(tmp)
        raise


def update(cache, today):
    cutoff = (today - timedelta(days=RETENTION_DAYS - 1)).isoformat()
    cutoff_ts = datetime.combine(today - timedelta(days=RETENTION_DAYS), datetime.min.time()).timestamp()
    files = cache["files"]
    found = list_files(cutoff_ts)
    for p in list(files):
        if p not in found:
            del files[p]

    jobs = []
    for p, (kind, size, mtime) in found.items():
        provider = "gemini" if kind in ("gemini_session", "t3_antigravity") else kind
        entry = files.get(p)
        if entry and entry["size"] == size and entry["mtime"] == mtime:
            continue
        if not entry or (kind not in ("gemini_session", "t3_antigravity") and size < entry["offset"]):
            # New or rewritten append-only file: start over.
            entry = files[p] = {"kind": provider, "offset": 0, "state": {}, "contrib": {}, "ids": {}, "size": -1, "mtime": 0}
        jobs.append((kind, p, entry["offset"], entry["state"]))

    if jobs:
        with ProcessPoolExecutor(min(WORKERS, len(jobs))) as pool:
            results = list(pool.map(parse, jobs, chunksize=8))
    else:
        results = []

    # Claude Code copies earlier messages into resumed and forked sessions,
    # so ids are deduplicated across all files, not only within one.
    # ids map to [day, model, comps] so a later, larger count for the same
    # response adds only the difference.
    owner = {}
    for p, entry in files.items():
        if entry["kind"] == "claude":
            for short in entry["ids"]:
                owner.setdefault(short, p)

    for path, data, offset, state in results:
        entry = files[path]
        if data is None:
            # Read failed: leave size/mtime stale so the file is retried.
            continue
        entry["offset"] = offset
        entry["size"], entry["mtime"] = found[path][1], found[path][2]
        if entry["kind"] == "claude":
            for key, (day, model, comps) in data.items():
                short = key[-24:]
                if owner.setdefault(short, path) != path:
                    continue
                old = entry["ids"].get(short)
                if old is None:
                    entry["ids"][short] = [day, model, comps]
                    add(entry["contrib"], day, model, comps)
                    continue
                new = [max(a, b) for a, b in zip(old[2], comps)]
                diff = [a - b for a, b in zip(new, old[2])]
                if any(diff):
                    old[2] = new
                    add(entry["contrib"], old[0], old[1], diff)
        elif entry["kind"] == "gemini":
            entry["contrib"] = data
        else:
            entry["state"] = state
            for day, models in data.items():
                for model, comps in models.items():
                    add(entry["contrib"], day, model, comps)

    for entry in files.values():
        for day in [d for d in entry["contrib"] if d < cutoff]:
            del entry["contrib"][day]


CLAUDE_NEW = re.compile(r"^claude-([a-z]+)-(\d+(?:-\d{1,2})?)(?:-\d{8})?$")
CLAUDE_OLD = re.compile(r"^claude-(\d+(?:-\d{1,2})?)-([a-z]+)(?:-\d{8})?$")


def pretty_model(provider, model):
    if provider == "claude":
        m = CLAUDE_NEW.match(model)
        if m:
            return "%s %s" % (m.group(1).capitalize(), m.group(2).replace("-", "."))
        m = CLAUDE_OLD.match(model)
        if m:
            return "%s %s" % (m.group(2).capitalize(), m.group(1).replace("-", "."))
    return model


def summarise(cache, today, price_of, prices_as_of):
    all_days = [(today - timedelta(days=i)).isoformat() for i in range(364, -1, -1)]
    daily = {d: {"date": d, "claude": 0, "codex": 0, "gemini": 0} for d in all_days}
    periods = {}
    for n in (1, 7, 30, 60, 90, 365):
        periods[str(n)] = {
            "first": (today - timedelta(days=n - 1)).isoformat(),
            "claude": 0,
            "codex": 0,
            "gemini": 0,
            "cost": {"claude": 0.0, "codex": 0.0, "gemini": 0.0},
            "unpriced": {"claude": 0, "codex": 0, "gemini": 0},
            "models": {},
        }

    rates = {}
    for entry in cache["files"].values():
        provider = entry["kind"]
        for day, models in entry["contrib"].items():
            for model, comps in models.items():
                total = sum(comps)
                if day in daily:
                    daily[day][provider] += total
                if model not in rates:
                    rates[model] = price_of(model)
                cost = prices.cost(rates[model], comps) if rates[model] else None
                for p in periods.values():
                    if day < p["first"]:
                        continue
                    p[provider] += total
                    name = pretty_model(provider, model)
                    slot = p["models"].setdefault((provider, name), {"comps": [0] * 5, "cost": 0.0, "unpriced": 0})
                    for i, v in enumerate(comps):
                        slot["comps"][i] += v
                    if cost is None:
                        slot["unpriced"] += total
                        p["unpriced"][provider] += total
                    else:
                        slot["cost"] += cost
                        p["cost"][provider] += cost

    out = {}
    for key, p in periods.items():
        models = []
        for (provider, name), slot in p["models"].items():
            c = slot["comps"]
            total = sum(c)
            models.append({
                "name": name,
                "provider": provider,
                "total": total,
                "input": c[0],
                "output": c[1],
                "cacheRead": c[2],
                "cacheWrite": c[3] + c[4],
                "cost": None if slot["unpriced"] >= total else round(slot["cost"], 4),
            })
        models.sort(key=lambda m: m["total"], reverse=True)
        out[key] = {
            "claude": p["claude"],
            "codex": p["codex"],
            "gemini": p["gemini"],
            "cost": {k: round(v, 4) for k, v in p["cost"].items()},
            "unpriced": p["unpriced"],
            "models": models,
        }
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "scanning": False,
        "pricesAsOf": prices_as_of,
        "daily": [daily[d] for d in all_days],
        "periods": out,
    }


def main():
    os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
    # Earlier cache formats hold the same log metadata; do not leave them behind.
    for old in ("tokens-v1.json", "tokens-v2.json", "tokens-v3.json", "tokens-v4.json"):
        try:
            os.unlink(os.path.join(CACHE_DIR, old))
        except FileNotFoundError:
            pass
    today = date.today()
    # One scan at a time; a second widget instance waits and reuses the result.
    with open(os.path.join(CACHE_DIR, "tokens.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cache = load_cache()
        update(cache, today)
        write_cache(cache)
    # Outside the lock: a slow price fetch must not hold up another instance.
    price_of, prices_as_of = prices.load(CACHE_DIR)
    print(json.dumps(summarise(cache, today, price_of, prices_as_of)))


if __name__ == "__main__":
    main()
