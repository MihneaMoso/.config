#!/usr/bin/env python3
"""Refresh OpenCode's custom-provider model lists from each provider's /models API.

Manual tool: no daemon, no watcher, no automatic sync. Dry-run by default.

What it does
------------
1. Reads every custom provider in opencode.jsonc (V2 "providers" and V1 "provider").
   A provider is included only if it has a baseURL, so built-ins are skipped.
2. Resolves each provider's {env:VAR} key from the process environment, falling
   back to a fish universal variable (fish is your interactive shell). The key
   is never printed or written anywhere.
3. Fetches that provider's model catalogue. Tries <baseURL>/models and
   <baseURL>/v1/models; uses whichever returns a JSON "data" list.
   On ANY failure (no key, network error, non-200, empty list) the provider is
   skipped entirely -- its models are never pruned on a bad fetch.
4. For each successfully fetched provider, edits ONLY its "models" object:
   - removes entries whose modelID no longer exists upstream
   - keeps surviving entries exactly as-is (name, family, capabilities, limits)
   - adds upstream models whose id matches a pattern in model-patterns.json
   - reports new upstream models that matched no pattern (not added)
5. Rewrites just those JSON blocks, leaving all other config text/comments alone.
   A backup copy of the config is written before any change.

Patterns (model-patterns.json)
------------------------------
One array of glob patterns per provider id; fnmatch syntax. Examples:
    "respan": ["claude-opus-*", "gpt-6*", "gemini-4-*"]
    "centai": ["*"]                  # mirror everything
    "crowllm": ["deepseek-*", "*:free"]
"*" means every model. An empty array means: prune dead models only, add none.
The file is seeded from the models you had configured when the script was created.

Usage
-----
    python3 sync-models.py                 # dry run, prints a summary
    python3 sync-models.py --apply         # write the config (with backup)
    python3 sync-models.py --apply --config /path/to/opencode.jsonc
    python3 sync-models.py --config ... --patterns ... --timeout 30

Exit codes: 0 = ok (or clean dry run), 1 = nothing changed, 2 = some provider
failed to fetch (its models were left untouched), 3 = fatal config/pattern error.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from fnmatch import fnmatch

DEFAULT_CONFIG = os.path.expanduser("~/.config/opencode/opencode.jsonc")
DEFAULT_PATTERNS = os.path.expanduser("~/.config/opencode/model-patterns.json")


# ---------- JSONC helpers ----------

def strip_jsonc(text):
    """Remove // and /* */ comments and trailing commas, respecting strings."""
    out = []
    i, n = 0, len(text)
    in_str = escaped = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(c)
        i += 1
    return re.sub(r",\s*([}\]])", r"\1", "".join(out))


def match_brace(text, start):
    """Index of the } matching the { at start, ignoring braces in strings."""
    depth = 0
    in_str = escaped = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
    raise ValueError("unbalanced braces in config")


def top_level_object_entries(text, key):
    """Yield (name, block_text, block_offset) for entries of a top-level object."""
    m = re.search(r'"' + re.escape(key) + r'"\s*:\s*\{', text)
    if not m:
        return []
    open_idx = text.index("{", m.start())
    close_idx = match_brace(text, open_idx)
    entries = []
    i = open_idx + 1
    while i < close_idx:
        if text[i] == '"':
            j = i + 1
            esc = False
            while j < close_idx:
                if esc:
                    esc = False
                elif text[j] == "\\":
                    esc = True
                elif text[j] == '"':
                    break
                j += 1
            name = text[i + 1:j]
            k = j + 1
            while k < close_idx and text[k] in " \t\r\n":
                k += 1
            if k < close_idx and text[k] == ":":
                k += 1
                while k < close_idx and text[k] in " \t\r\n":
                    k += 1
                if k < close_idx and text[k] == "{":
                    end = match_brace(text, k)
                    entries.append((name, text[k:end + 1], k))
                    i = end + 1
                    continue
            i = j + 1
        else:
            i += 1
    return entries


def models_block_span(provider_block):
    m = re.search(r'"models"\s*:\s*\{', provider_block)
    if not m:
        return None
    open_idx = provider_block.index("{", m.start())
    return open_idx, match_brace(provider_block, open_idx)


def indent_of_models_line(provider_block, models_open):
    line_start = provider_block.rfind("\n", 0, models_open) + 1
    return len(provider_block[line_start:models_open]) - len(
        provider_block[line_start:models_open].lstrip(" ")
    )


def render_models(models, base_indent):
    dumped = json.dumps(models, indent=2, ensure_ascii=False)
    lines = dumped.split("\n")
    body = [lines[0]] + [" " * base_indent + ln for ln in lines[1:]]
    return "\n".join(body)


# ---------- provider / key handling ----------

def resolve_key(var):
    if not var:
        return None
    val = os.environ.get(var)
    if val:
        return val
    fish = shutil.which("fish")
    if fish:
        try:
            res = subprocess.run(
                [fish, "-c", "echo $" + var],
                capture_output=True, text=True, timeout=5, check=False,
            )
            val = res.stdout.strip()
            if val:
                return val
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def fetch_model_ids(base_url, key, timeout):
    base = base_url.rstrip("/")
    candidates = (
        [base + "/models", base + "/v1/models"]
        if base.endswith("/v1")
        else [base + "/v1/models", base + "/models"]
    )
    for url in candidates:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": "Bearer " + key,
                    "User-Agent": "Mozilla/5.0 (compatible; opencode-model-sync/1.0)",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
            continue
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            continue
        ids = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = row.get("id") or row.get("model") or row.get("name")
            if isinstance(mid, str) and mid:
                ids.append(mid)
        if ids:
            return ids, url
    return None, None


def provider_settings(provider):
    settings = provider.get("settings") or provider.get("options") or {}
    base = settings.get("baseURL")
    api_key = settings.get("apiKey", "")
    m = re.fullmatch(r"\{env:([^}]+)\}", str(api_key))
    var = m.group(1) if m else None
    return base, var


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--patterns", default=DEFAULT_PATTERNS)
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    ap.add_argument("--timeout", type=int, default=20)
    args = ap.parse_args()

    try:
        with open(args.config, encoding="utf-8") as f:
            text = f.read()
        data = json.loads(strip_jsonc(text))
        with open(args.patterns, encoding="utf-8") as f:
            patterns = json.load(f)
        if not isinstance(patterns, dict):
            raise ValueError("model-patterns.json must be a JSON object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("ERROR reading config/patterns: " + str(exc), file=sys.stderr)
        return 3

    providers = data.get("providers") or data.get("provider") or {}
    detected = []
    for section in ("providers", "provider"):
        detected.extend(
            (name, block, offset) for name, block, offset in top_level_object_entries(text, section)
        )
    print("Detected custom providers: " + ", ".join(sorted(providers)) or "(none)")
    print("Mode: " + ("APPLY" if args.apply else "DRY RUN (use --apply to write)"))
    print()

    replacements = []  # (absolute start, absolute end, rendered block)
    changed = False
    failed = 0

    for name, block, block_offset in detected:
        provider = providers.get(name, {})
        base, var = provider_settings(provider)
        if not base:
            print(f"[{name}] skipped: no baseURL (built-in provider)")
            continue
        key = resolve_key(var)
        if not key:
            print(f"[{name}] SKIPPED: key from {var or 'config'} unavailable")
            failed += 1
            continue
        ids, url = fetch_model_ids(base, key, args.timeout)
        if ids is None:
            print(f"[{name}] SKIPPED: could not fetch models from {base} (models left untouched)")
            failed += 1
            continue
        upstream = set(ids)
        current = provider.get("models") or {}
        pats = patterns.get(name, [])

        kept, dead = {}, []
        for cfg_key, entry in current.items():
            mid = entry.get("modelID", cfg_key) if isinstance(entry, dict) else cfg_key
            if mid in upstream:
                kept[cfg_key] = entry
            else:
                dead.append(mid)

        known = {
            (entry.get("modelID", cfg_key) if isinstance(entry, dict) else cfg_key)
            for cfg_key, entry in kept.items()
        }
        added = []
        unmatched = []
        for mid in ids:
            if mid in known:
                continue
            if any(fnmatch(mid, p) for p in pats):
                kept[mid] = {
                    "modelID": mid,
                    "name": mid,
                    "family": mid.split("-")[0],
                    "capabilities": {
                        "tools": True,
                        "input": ["text"],
                        "output": ["text"],
                    },
                }
                added.append(mid)
                known.add(mid)
            else:
                unmatched.append(mid)

        print(f"[{name}] {url}")
        print(f"  upstream={len(upstream)} kept={len(kept)} removed={len(dead)} added={len(added)} unmatched_new={len(unmatched)}")
        if dead:
            print("  removed: " + ", ".join(sorted(dead)))
        if added:
            print("  added:   " + ", ".join(added))
        if unmatched:
            preview = ", ".join(sorted(unmatched)[:8])
            more = "" if len(unmatched) <= 8 else f" (+{len(unmatched) - 8} more)"
            print("  new but no matching pattern (not added): " + preview + more)

        if dead or added:
            changed = True
            span = models_block_span(block)
            if span is None:
                print(f"  WARNING: no models block found in text; [{name}] not written", file=sys.stderr)
                continue
            m_open, m_close = span
            indent = indent_of_models_line(block, m_open)
            rendered = render_models(kept, indent)
            replacements.append((block_offset + m_open, block_offset + m_close, rendered))

    print()
    if not changed:
        print("Nothing to change.")
        return 2 if failed else 1
    if not args.apply:
        print("Dry run only. Re-run with --apply to write the config.")
        return 2 if failed else 0

    backup = args.config + ".bak"
    shutil.copy2(args.config, backup)
    print("Backup written to " + backup)
    for start, end, rendered in sorted(replacements, reverse=True):
        text = text[:start] + rendered + text[end + 1:]
    with open(args.config, "w", encoding="utf-8") as f:
        f.write(text)
    print("Updated " + args.config)
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
