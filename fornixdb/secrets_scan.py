"""Rows that look like they hold a credential — propose-not-dispose.

A store that goes online (a hosted server, a connector) makes every row
reachable by every client the owner authorizes. Before that, the owner should
see which memories carry something that belongs in a password manager instead:
private keys, API keys and tokens, passwords written out, URLs with a login in
them.

The scan only REPORTS. It never edits, hides or deletes a row; the owner
decides, and acts with the usual verbs (supersede with a version that says
"stored in the Keychain", or `forget`). Superseded rows are scanned too: they
stay recoverable through `show` and `lineage`, and a push carries them.

A reviewed row the owner keeps as it is is accepted with `tag <id> secret-ok`
and is not listed again.

The secret itself is never printed: each finding shows a masked form (first
characters and length) inside a little of the surrounding text, enough to
recognize it.
"""

from __future__ import annotations

import re

# (kind, pattern, group holding the secret). Specific shapes first: the first
# kind to match a span wins, so a generic "token = ..." does not relabel a key
# whose vendor shape is known.
_PATTERNS: list[tuple[str, re.Pattern, int]] = [
    ("private key", re.compile(
        r"(-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----)"), 1),
    ("Anthropic API key", re.compile(r"\b(sk-ant-[A-Za-z0-9_-]{20,})"), 1),
    ("OpenAI-style API key", re.compile(r"\b(sk-(?:proj-)?[A-Za-z0-9_-]{32,})"), 1),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"), 1),
    ("AWS access key id", re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"), 1),
    ("Google API key", re.compile(r"\b(AIza[0-9A-Za-z_-]{35})"), 1),
    ("Slack token", re.compile(r"\b(xox[abprs]-[A-Za-z0-9-]{10,})"), 1),
    ("Stripe live key", re.compile(r"\b([rs]k_live_[0-9A-Za-z]{16,})"), 1),
    ("JSON web token", re.compile(
        r"\b(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"), 1),
    ("authenticator secret", re.compile(r"(otpauth://\S*secret=[A-Z2-7]{16,}\S*)", re.I), 1),
    ("bearer token", re.compile(r"\bBearer\s+([A-Za-z0-9._~+/=-]{24,})"), 1),
    ("login in a URL", re.compile(r"(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,30}://[^\s:/@]+:([^\s@/]{3,})@", re.I), 1),
    ("FornixDB token or pass", re.compile(r"\b(fdbp?_[A-Za-z0-9_-]{20,})"), 1),
    # DB_PASSWORD=…, "password": "…", password for the db: …, pw: …. The value
    # runs to its closing quote, or to the next space: whatever follows a comma
    # may be the rest of the password, so it is never shown.
    ("password or key written out", re.compile(
        r"(?<![A-Za-z0-9])(?:[A-Za-z0-9]{1,40}[_-]){0,6}"
        r"(?:password|passwd|passphrase|pwd|pw|(?<=_)pass|pass ?code|secret[_-]key|secret|"
        r"api[ _-]?key|access[ _-]?key|auth[ _-]?token|token)\\?[\"'`]?"
        r"(?:\s+(?:for|to|of|on)(?:\s+[^\s:=]{1,40}){1,5}?)?"
        r"(?:\s+(?:is|was|=|:)|\s*[:=])\s*\\?[\"'`]?"
        r"((?<=[\"'`])[^\"'`\n]{6,200}|(?<![\"'`])[^\s\"'`]\S{5,})", re.I), 1),
]

# values that a "password is X" pattern catches but that are plainly not one
_NOT_A_VALUE = re.compile(
    r"^(?:[<{$%*\[(]|\.\.\.|…|x{3,}|argon|pbkdf|"
    r"(?:redacted|hidden|unset|none|null|"
    r"required|optional|example|placeholder|changeme|env|environment|keychain|"
    r"prompt|stored|saved|set|the|a|an|in|on|from|via|with|not|never|same|"
    r"shown|scrubbed|removed|rotated|revoked|generated|hashed|totp)(?![A-Za-z0-9]))",
    re.I)


def _plausible(kind: str, value: str) -> bool:
    if kind != "password or key written out":
        return True
    if _NOT_A_VALUE.match(value):
        return False
    v = re.sub(r"\s+", "", value).rstrip(".,:;!?)]}>\"'`\\")
    if len(v) < 6:
        return False
    classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    # a plain lowercase word ("password is incorrect") is prose, not a password
    return classes >= 2


def mask(value: str) -> str:
    if value.startswith("-----BEGIN"):
        return value
    head = value[:4] if len(value) >= 12 else value[:2]
    return f"{head}…({len(value)} chars)"


def find(text: str) -> list[dict]:
    """Findings in one string: [{kind, masked, context}], one per span. Every
    detected span is masked wherever it falls in any finding's context, so a
    second secret near the first is never shown either."""
    if not text:
        return []
    hits = []                                   # (start, end, kind, value)
    for kind, pat, g in _PATTERNS:
        for m in pat.finditer(text):
            s, e = m.span(g)
            if any(s < he and hs < e for hs, he, _, _ in hits):
                continue
            value = m.group(g)
            if _plausible(kind, value):
                hits.append((s, e, kind, value))
    hits.sort()
    # every other place a found value repeats is masked too (not a new finding)
    spans = list(hits)
    for _, _, k, v in hits:
        i = text.find(v)
        while i != -1:
            if not any(i < se and ss < i + len(v) for ss, se, _, _ in spans):
                spans.append((i, i + len(v), k, v))
            i = text.find(v, i + 1)
    spans.sort()

    def render(lo: int, hi: int) -> str:
        for hs, he, _, _ in spans:               # widen so no span is cut in half
            if hs < lo < he:
                lo = hs
            if hs < hi < he:
                hi = he
        parts, pos = [], lo
        for hs, he, _, v in spans:
            if he <= lo or hs >= hi:
                continue
            parts.append(text[pos:hs])
            parts.append(mask(v))
            pos = he
        parts.append(text[pos:hi])
        return (("…" if lo else "") + "".join(parts).replace("\n", " ")
                + ("…" if hi < len(text) else ""))

    return [{"kind": k, "masked": mask(v),
             "context": render(max(0, s - 40), min(len(text), e + 20))}
            for s, e, k, v in hits]


def scan(conn, *, include_superseded: bool = True, limit: int | None = None) -> list[dict]:
    """Every row (gist + detail) with at least one finding, newest first:
    [{id, date, project, superseded, findings: [...]}]."""
    q = ("SELECT id, event_time, project, superseded_by, gist, detail FROM memory "
         "WHERE id NOT IN (SELECT mt.memory_id FROM memory_topic mt "
         "JOIN topic t ON t.id = mt.topic_id WHERE t.name = 'secret-ok')"
         + ("" if include_superseded else " AND superseded_by IS NULL")
         + " ORDER BY id DESC")
    rows = []
    for r in conn.execute(q):
        f = find(r[4] or "") + find(r[5] or "")
        if f:
            rows.append({"id": r[0], "date": (r[1] or "")[:10], "project": r[2],
                         "superseded": r[3] is not None, "findings": f})
            if limit and len(rows) >= limit:
                break
    return rows
