"""Turn text copied (usually OCR'd) from electoral-roll PDFs into voter records.

Handles the ECI electoral-roll layout in English ("Name:", "Fathers Name:",
"House Number:", "Age: 43 Gender: Female") and Telugu ("ఓటరు పేరు", "తండ్రి పేరు",
"ఇంటి సంఖ్య", "వయస్సు", "లింగము"), plus the older SEC Telangana Telugu format.

OCR reads the 3-column card grid out of order: two names land on one line, an
age line shows up after the next card, and voter IDs drift away from their
serial numbers. So instead of slicing the text into blocks, the parser:
  1. splits the text into pages and turns every line into tokens
     (labelled fields, serial numbers, EPIC voter IDs);
  2. starts a record at every voter name and gives each later field to the
     open record that is waiting for exactly that field;
  3. matches serial numbers and voter IDs to records, fills serial gaps, and
     writes a note in the "Check" column wherever a value had to be guessed.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from io import BytesIO

TE = "\u0C00-\u0C7F"  # Telugu block
HAS_TE = re.compile(f"[{TE}]")
OTHER_INDIC = re.compile("[\u0900-\u0BFF\u0C80-\u0DFF]")
EPIC_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{3}\d{7})(?![0-9])")
NOISE_RE = re.compile(r"\b(?:Photo|Available)\b", re.I)
ORDER = {"NAME": 0, "REL": 1, "HOUSE": 2, "AGE": 3, "GENDER": 4}
COLUMNS = ["S.No", "Voter ID", "Name", "Relation", "Relation Name", "House No",
           "Age", "Gender", "Section", "Part No", "Page", "Check"]

# (kind, sub-type, regex). Relation labels come before the bare English "Name".
_LABELS = [
    ("REL", "Father", r"Father'?s?\s*Name\s*:*"),
    ("REL", "Husband", r"Husband'?s?\s*Name\s*:*"),
    ("REL", "Mother", r"Mother'?s?\s*Name\s*:*"),
    ("REL", "Wife", r"Wife'?s?\s*Name\s*:*"),
    ("REL", "Guardian", r"Guardian'?s?\s*Name\s*:*"),
    ("REL", "Other", r"Others?\s*:+"),
    ("NAME", "", r"(?<![A-Za-z'])Name\b\s*:*"),
    ("HOUSE", "", r"House\s*(?:Number|No\.?)\s*:*"),
    ("AGE", "", r"Age\s*:*(?=\s*(?:\d|$))"),
    ("GENDER", "", r"Gender\s*:*"),
    ("NAME", "", r"ఓటరు\s*పేరు(?:\s*పేరు)?\s*:*"),
    ("REL", "Father", r"తండ్రి\s*పేరు\s*:*"),
    ("REL", "Husband", r"భర(?:్త)?\s*పేరు\s*:*"),
    ("REL", "Mother", r"తల్లి\s*పేరు\s*:*"),
    ("REL", "Wife", r"భార్య\s*పేరు\s*:*"),
    ("REL", "Other", r"ఇతరులు\s*:+"),
    ("HOUSE", "", r"ఇంటి\s*(?:నెంబరు|నంబరు|నంబర్|నెం|నం)\.?\s*:*|(?:ఇం)?టి\s*సంఖ్య\s*:*"),
    ("AGE", "", r"వయస్సు\s*:*(?=\s*(?:\d|$))|వయసు\s*:*(?=\s*(?:\d|$))"),
    ("GENDER", "", r"(?:లి)?ంగము\s*:*|లింగం\s*:*"),
    ("GVAL", "", f"(?<![{TE}])(?:పురుషులు|పురుషుడు|స్త్రీలు|స్త్రీ|థర్డ్\\s*జెండర్|ట్రాన్స్\\s*జెండర్)(?![{TE}])"),
]
_LABEL_RE = re.compile("|".join(f"(?P<L{i}>{rx})" for i, (_, _, rx) in enumerate(_LABELS)))

_HEADER_RE = re.compile("|".join([
    r"Assembly\s*Constituency", r"Parliamentary\s*Constituency", r"\bPart\s*No\b",
    r"Total\s*Pages", r"Age\s*as\s*on", r"Modified\s*as\s*per", r"Date\s*of\s*(?:Updation|Publication)",
    r"ELECTORAL\s*ROLL", r"Polling\s*Station", r"Section\s*No", r"Signature\s*of",
    r"Registration\s*Officer", r"sections\s*in\s*the\s*part", r"Name\s*and\s*Reservation",
    r"శాసన\s*సభ", r"నియోజక\s*వర్గం", r"భాగం\s*సంఖ్య", r"మొత్తం\s*పేజీలు", r"వయస్సు\s*లెక్కింపు",
    r"అనుబంధం", r"ప్రచురణ\s*తేదీ", r"విభాగం\s*సంఖ్య", r"పోలింగ్\s*(?:స్టేషన్|కేంద్ర)",
    r"ఓటర్ల\s*(?:జాబితా|నమోదు|సంఖ్య)",
]), re.I)
_FOOTER_RE = re.compile(r"Total\s*Pages\s*\d+\s*[-–]?\s*Page\s*(\d+)|మొత్తం\s*పేజీలు\s*\d+\s*[-–]?\s*పేజీ\s*(\d+)", re.I)
_PAGE_TOP_RE = re.compile(r"Assembly\s*Constituency\s*No\.?\s*and\s*Name|శాసనసభ\s*నియోజకవర్గం\s*సంఖ్య\s*మరియు\s*పేరు", re.I)
_SECTION_RE = re.compile(r"(?:Section\s*No\.?\s*(?:and|&)\s*Name|విభాగం\s*సంఖ్య\s*మరియు\s*పేరు)\s*:*\s*(\d+)\s*[-–]?\s*(.*)", re.I)
_COVER_RE = re.compile(r"NUMBER\s*OF\s*ELECTORS|Details\s*of\s*Revision|ఓటర్ల\s*సంఖ్య|సవరణ\s*వివరాలు", re.I)
_LABEL_FRAGMENTS = {"ఇంటి", "ఓటరు", "తండ్రి", "భర్త", "తల్లి", "పేరు", "సంఖ్య", "వయస్సు", "లింగము",
                    "name", "house", "number", "age", "gender"}
_LEGACY_RE = re.compile(r"ఓటరు\s*ఐడి")
_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)


@dataclass
class Tok:
    kind: str          # SERIAL, ID, NAME, REL, HOUSE, AGE, GENDER, CONT, SECTION
    value: object
    line: int
    sub: str = ""
    idline: bool = False
    virtual: bool = False
    rec: "Rec | None" = None
    used: bool = False


@dataclass
class Rec:
    idx: int
    section: str = ""
    name: str = ""
    rel_type: str = ""
    rel_name: str = ""
    house: str = ""
    age: "int | None" = None
    gender: str = ""
    serial: "int | None" = None
    serial_src: str = ""
    epic: str = ""
    epic_src: str = ""
    epic_pos: "int | None" = None
    page: "int | None" = None
    filled: set = field(default_factory=set)
    weak: set = field(default_factory=set)
    last_seq: int = 0
    tok_index: int = 0
    name_tok: "Tok | None" = None

    def lacks(self, kind):
        return kind not in self.filled or kind in self.weak

    def stage(self):
        return max((ORDER[k] for k in self.filled if k not in self.weak), default=-1)


@dataclass
class ParseResult:
    records: list
    metadata: dict
    warnings: list
    language: str
    fmt: str


# ----------------------------------------------------------------- cleaning ---
def _lines(text):
    text = unicodedata.normalize("NFC", text or "").translate(_ZW)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").replace("\t", " ")
    text = text.replace("|", " ").replace("：", ":")
    out = []
    for ln in text.split("\n"):
        ln = re.sub(r" {2,}", " ", ln).strip()
        if ln:
            out.append(ln)
    return out


def _clean_name(v):
    v = EPIC_RE.sub(" ", NOISE_RE.sub(" ", v))
    v = re.sub(r"[#\"“”_*]", " ", v)
    if HAS_TE.search(v):  # Telugu value: Latin / other-script bits are OCR noise ("ED", "SELL")
        v = " ".join(w for w in v.split() if HAS_TE.search(w) and not OTHER_INDIC.search(w))
    else:
        v = re.sub(r"\d+", " ", v)
    return re.sub(r"\s+", " ", v).strip(" :;,.-")


def _clean_house(v):
    v = EPIC_RE.sub(" ", NOISE_RE.sub(" ", v))
    v = re.sub(r"[#\"“”]", " ", v)
    v = re.split(r"\s:\s|\s:$", v)[0]  # "3-5-694/1 : 3-5" -> "3-5-694/1"
    v = re.split(f"\\s\\S*సు(?![{TE}])", v)[0]  # garbled "వయస్సు" glued to the house no.
    return re.sub(r"\s+", " ", v).strip(" :;,-")


def _fix_age(s):
    if len(s) >= 4 and len(s) % 2 == 0 and s[: len(s) // 2] == s[len(s) // 2:]:
        s = s[: len(s) // 2]  # OCR doubled the digits: "3333" -> "33"
    v = int(s)
    if v > 120 and len(s) >= 3:
        v = int(s[:2])  # "595" -> 59
    return v


def _parse_age(v):
    ages = [_fix_age(n) for n in re.findall(r"\d+", v or "")]
    for a in ages:
        if 18 <= a <= 120:
            return a
    return ages[0] if ages else None


def _norm_gender(v):
    s = NOISE_RE.sub(" ", v or "").strip().lower()
    if not s:
        return ""
    if "పురుష" in s or s.startswith("m"):
        return "Male"
    if "స్త్రీ" in s or s.startswith("f"):
        return "Female"
    if any(k in s for k in ("third", "trans", "other", "థర్డ్", "ట్రాన్స్", "ఇతర")) or s.startswith("t"):
        return "Third Gender"
    return ""


def detect_language(text):
    te = len(HAS_TE.findall(text or ""))
    en = len(re.findall(r"[A-Za-z]", text or ""))
    if te and te >= en:
        return "Telugu"
    return "English" if en else "Unknown"


# --------------------------------------------------------------- tokenising ---
def _id_line(s):
    """Tokens of a line holding only serial numbers / voter IDs (plus noise), else None."""
    out = []
    for raw in s.replace(",", " ").split():
        t = raw.strip("#.:;()[]'\"")
        if not t:
            continue
        if EPIC_RE.fullmatch(t):
            out.append(("ID", t))
        elif t.isdigit() and len(t) <= 4:
            out.append(("SERIAL", int(t)))
        elif len(t) == 1 and t.isascii() or t.lower() in ("photo", "available"):
            continue
        else:
            return None
    return out  # [] = noise-only line ("Photo", "Available Available", "#")


def _tokenize(line, li):
    s = line
    if _HEADER_RE.search(s):
        m = _SECTION_RE.search(s)
        if m:
            return [Tok("SECTION", f"{m.group(1)}-{m.group(2).strip(' :-')}".strip("-"), li)]
        return []
    ids = _id_line(s)
    if ids is not None:
        toks = [Tok(k, v, li, idline=True) for k, v in ids if not (k == "SERIAL" and v == 0)]
        return toks
    found = []  # (start, end, kind, sub)
    for m in EPIC_RE.finditer(s):
        found.append((m.start(), m.end(), "ID", ""))
    blank = EPIC_RE.sub(lambda m: " " * len(m.group(0)), s)
    for m in _LABEL_RE.finditer(blank):
        kind, sub, _ = _LABELS[int(m.lastgroup[1:])]
        found.append((m.start(), m.end(), kind, sub))
    if not any(f[2] != "ID" for f in found):
        if found:  # IDs mixed with leftover text
            return [Tok("ID", s[a:b], li) for a, b, _, _ in found]
        return [Tok("CONT", s, li)]
    found.sort()
    toks = []
    lead = re.match(r"^\s*#?\s*(\d{1,4})\s+", blank)
    if lead and lead.end() <= found[0][0] + 1 and not blank[: found[0][0]].strip(" #0123456789"):
        toks.append(Tok("SERIAL", int(lead.group(1)), li))
    for i, (a, b, kind, sub) in enumerate(found):
        if kind == "ID":
            toks.append(Tok("ID", s[a:b], li))
            continue
        nxt = next((f[0] for f in found[i + 1:] if f[2] != "ID"), len(s))
        val = blank[b:nxt]
        if kind == "GVAL":
            toks.append(Tok("GENDER", _norm_gender(s[a:b]), li))
        elif kind == "GENDER":
            g = _norm_gender(val)
            if g or not (i + 1 < len(found) and found[i + 1][2] == "GVAL"):
                toks.append(Tok("GENDER", g, li))
        elif kind == "AGE":
            toks.append(Tok("AGE", _parse_age(val), li))
        elif kind == "HOUSE":
            toks.append(Tok("HOUSE", _clean_house(val), li))
        else:
            toks.append(Tok(kind, _clean_name(val), li, sub=sub))
    return toks


def _segments(lines):
    """Split lines into pages. Yields (page_no, tokens)."""
    start = 0
    for i, ln in enumerate(lines):
        m = _FOOTER_RE.search(ln)
        if m and (m.group(1) or m.group(2)) == "1":
            start = i + 1
            break
    else:
        if any(_COVER_RE.search(ln) for ln in lines[:80]):
            start = next((i for i, ln in enumerate(lines) if _PAGE_TOP_RE.search(ln)), 0)
    seg, page_no, last_page = [], None, 0
    for li in range(start, len(lines)):
        ln = lines[li]
        footer = _FOOTER_RE.search(ln)
        if footer or (_PAGE_TOP_RE.search(ln) and any(t.kind == "NAME" for t in seg)):
            if footer:
                page_no = int(footer.group(1) or footer.group(2))
            if seg:
                last_page = page_no or last_page + 1
                yield last_page, seg
            seg, page_no = [], None
            if footer:
                continue
        seg.extend(_tokenize(ln, li))
    if seg:
        yield (page_no or last_page + 1), seg


def _add_virtual_serials(toks):
    """'KGY1936665 5 KGY1936400' -> the leading ID belongs to serial 4; add 4 if OCR lost it."""
    have = {t.value for t in toks if t.kind == "SERIAL"}
    out = []
    for i, t in enumerate(toks):
        if (t.kind == "ID" and t.idline and i + 1 < len(toks) and toks[i + 1].kind == "SERIAL"
                and toks[i + 1].line == t.line and (i == 0 or toks[i - 1].line != t.line)):
            want = toks[i + 1].value - 1
            if want >= 1 and want not in have:
                out.append(Tok("SERIAL", want, t.line, idline=True, virtual=True))
                have.add(want)
        out.append(t)
    return out


# ----------------------------------------------------------- record building ---
def _set(r, kind, tok, weak=False):
    v = tok.value
    if kind != "NAME" and v in (None, ""):
        return
    if kind == "NAME":
        r.name = v
    elif kind == "REL":
        r.rel_type, r.rel_name = tok.sub, v
    elif kind == "HOUSE":
        r.house = v
    elif kind == "AGE":
        r.age = v
    elif kind == "GENDER":
        r.gender = v
    r.filled.add(kind)
    (r.weak.add if weak else r.weak.discard)(kind)
    tok.rec = r


def _inconsistent(r, kind, tok, gender_hint):
    gender = gender_hint if kind == "AGE" else (tok.value if kind == "GENDER" else r.gender)
    rel = tok.sub if kind == "REL" else r.rel_type
    return (rel == "Husband" and gender == "Male") or (rel == "Wife" and gender == "Female")


def _pick(recs, kind, tok, gender_hint, events, owner=None):
    """Open record waiting for this field. Returns (record, is_stale)."""
    want, best, best_key = ORDER[kind], None, None
    if owner is not None and owner.lacks(kind) and owner.stage() < want:
        return owner, False  # "ఓటరు పేరు: X తండ్రి పేరు: Y" on one line -> Y belongs to X
    for r in recs:
        if not r.lacks(kind) or r.stage() >= want:
            continue
        # stale: since r was last touched, newer cards received 2+ fields
        stale = sum(1 for s, ri in events if s > r.last_seq and ri > r.idx) >= 2
        key = (_inconsistent(r, kind, tok, gender_hint), stale, r.stage() != want - 1, r.idx)
        if best_key is None or key < best_key:
            best, best_key = r, key
    return best, bool(best_key and best_key[1])


def _take_serial(r, pending, recs, orphans):
    chain = [pending[-1]]  # serials on the latest line, plus earlier ones that continue the run
    for t in reversed(pending[:-1]):
        if t.line == chain[0].line or t.value == chain[0].value - 1:
            chain.insert(0, t)
        else:
            break
    stale = pending[: len(pending) - len(chain)]
    first = chain[0]
    r.serial, r.serial_src, first.rec = first.value, "virtual" if first.virtual else "text", r
    pending[:] = chain[1:]
    for t in stale:  # a serial printed after its own card: give it to the last card without one
        target = next((x for x in reversed(recs) if x.serial is None), None)
        if target is not None:
            target.serial, target.serial_src, t.rec = t.value, "text", target
        else:
            orphans.append(t)


def _append_cont(tok, prev):
    """Continuation line of a wrapped name/house value."""
    r = prev.rec
    text = re.sub(r"[#\"“”]", " ", NOISE_RE.sub(" ", tok.value)).strip(" :;,-")
    if r is None or not re.search(r"[A-Za-z]{2}|[" + TE + "]{2}", text) or len(text.split()) > 5:
        return
    words = text.split()
    if all(w.lower() in _LABEL_FRAGMENTS for w in words):
        return
    attr = {"NAME": "name", "REL": "rel_name", "HOUSE": "house"}[prev.kind]
    cur = getattr(r, attr)
    if prev.kind == "HOUSE":
        text = _clean_house(text)
    else:
        te_cur, te_txt = bool(HAS_TE.search(cur)), bool(HAS_TE.search(text))
        if cur and te_cur != te_txt:  # script mismatch -> OCR noise such as "S", "ED"
            return
        if not te_txt and re.search(r"\d", text):
            return
        text = _clean_name(text)
    if not text or cur.endswith(text):
        return
    setattr(r, attr, f"{cur} {text}".strip())
    tok.rec = r


def _assemble(toks, page, section):
    recs, pending, orphans, buffered, events = [], [], [], {}, []
    seq, i, prev, owner = 0, 0, None, None
    while i < len(toks):
        t, seq = toks[i], seq + 1
        k = t.kind
        if k == "SECTION":
            section = t.value
        elif k == "SERIAL":
            pending.append(t)
        elif k == "NAME":
            r = Rec(len(recs), section=section, page=page, last_seq=seq, tok_index=i, name_tok=t)
            _set(r, "NAME", t)
            if pending:
                _take_serial(r, pending, recs, orphans)
            for bk, bt in buffered.items():  # fields OCR printed before this name
                _set(r, bk, bt, weak=True)
            buffered = {}
            recs.append(r)
            owner = r
        elif k in ("REL", "HOUSE", "AGE", "GENDER"):
            pair = None
            if k == "AGE" and i + 1 < len(toks) and toks[i + 1].kind == "GENDER" and toks[i + 1].line == t.line:
                pair = toks[i + 1]
            if t.value not in (None, ""):
                own = owner if owner is not None and owner.name_tok.line == t.line else None
                r, stale = _pick(recs, k, t, pair.value if pair else None, events, own)
                nxt = toks[i + (2 if pair else 1)] if i + (2 if pair else 1) < len(toks) else None
                if stale and nxt is not None and nxt.kind == "NAME":
                    r = None  # field printed just before its own name (seen in Telugu OCR)
                if r is None:
                    buffered[k] = t
                else:
                    _set(r, k, t)
                    events.append((seq, r.idx))
                    r.last_seq = seq
                if pair is not None and pair.value:
                    if r is not None and r.lacks("GENDER"):
                        _set(r, "GENDER", pair)
                    elif r is None:
                        buffered["GENDER"] = pair
                    else:
                        r2, _ = _pick(recs, "GENDER", pair, None, events)
                        if r2 is not None:
                            _set(r2, "GENDER", pair)
                    i += 1
                    t = pair
        elif k == "CONT":
            if prev is not None and prev.kind in ("NAME", "REL", "HOUSE") and prev.line == t.line - 1:
                _append_cont(t, prev)
                if t.rec is not None:
                    t.rec.last_seq = seq
        prev = t if k != "SECTION" else prev
        i += 1
    orphans.extend(pending)
    return recs, orphans, section


# ------------------------------------------------- serial gaps and voter IDs ---
def _fill_serials(pages):
    assigned = {r.serial for _, _, recs in pages for r in recs if r.serial is not None}
    for pi, (_, _, recs) in enumerate(pages):
        todo = [r for r in recs if r.serial is None]
        if not todo:
            continue
        k, have = len(todo), [r.serial for r in recs if r.serial is not None]
        prev_max = max((r.serial for _, _, rs in pages[:pi] for r in rs if r.serial is not None), default=None)
        next_min = min((r.serial for _, _, rs in pages[pi + 1:] for r in rs if r.serial is not None), default=None)
        lo = prev_max + 1 if prev_max is not None else max(1, (min(have) if have else 1) - k)
        hi = next_min - 1 if next_min is not None else (max(have) if have else lo - 1) + k
        cands = [v for v in range(lo, hi + 1) if v not in assigned]
        if have:
            inside = [v for v in cands if min(have) <= v <= max(have)]
            if len(inside) == k:
                cands = inside
        if len(cands) == k:  # only when the gap count matches exactly
            for r, v in zip(todo, cands):
                r.serial, r.serial_src = v, "inferred"
                assigned.add(v)


def _assign_ids(toks, recs, unmatched):
    by_serial = {}
    for r in recs:
        if r.serial is not None:
            by_serial.setdefault(r.serial, []).append(r)

    def give(r, epic, src, j):
        if r is not None and not r.epic:
            r.epic, r.epic_src, r.epic_pos = epic, src, j
            return True
        return False

    def give_serial(value, epic, j):
        rs = by_serial.get(value, [])
        return len(rs) == 1 and give(rs[0], epic, "line", j)

    # neighbours are judged without section markers and unused noise lines
    toks = [t for t in toks if t.kind != "SECTION" and not (t.kind == "CONT" and t.rec is None)]
    pos = {id(t): j for j, t in enumerate(toks)}
    for r in recs:
        r.tok_index = pos.get(id(r.name_tok), r.tok_index)
    lone = []
    for j, t in enumerate(toks):  # 1) "12 TDZ0994252" and "TDZ0994252 13 ..." on one line
        if t.kind != "ID":
            continue
        prev = toks[j - 1] if j else None
        nxt = toks[j + 1] if j + 1 < len(toks) else None
        if prev is not None and prev.kind == "SERIAL" and prev.line == t.line and not prev.used:
            prev.used = True
            if not give_serial(prev.value, t.value, j):
                unmatched.append((t.value, prev.value))
        elif (nxt is not None and nxt.kind == "SERIAL" and nxt.line == t.line
              and (prev is None or prev.line != t.line)):
            if not give_serial(nxt.value - 1, t.value, j):
                unmatched.append((t.value, nxt.value - 1))
        else:
            lone.append(j)

    for j in list(lone):  # 2) ID printed just before a voter name
        n = toks[j + 1] if j + 1 < len(toks) else None
        if n is not None and n.kind == "NAME" and give(n.rec, toks[j].value, "near", j):
            lone.remove(j)
    for j in list(lone):  # 3) ID on the line after a lone serial number
        p = toks[j - 1] if j else None
        if p is not None and p.kind == "SERIAL" and not p.used:
            rs = by_serial.get(p.value, [])
            if len(rs) == 1 and give(rs[0], toks[j].value, "near", j):
                p.used = True
                lone.remove(j)

    order = sorted(recs, key=lambda r: r.tok_index)

    def run_before(j):
        """Cards without an ID read since the last card whose ID was printed before j."""
        run = []
        for r in reversed([r for r in order if r.tok_index < j]):
            if r.epic:
                if r.epic_pos is not None and r.epic_pos < j:
                    break
                continue  # its ID is printed later: look past it
            run.append(r)
        return run[::-1]

    batches = []  # consecutive IDs = OCR printed a column's IDs together, in card order
    for j in lone:
        if batches and j == batches[-1][-1] + 1:
            batches[-1].append(j)
        else:
            batches.append([j])
    for b in batches:
        if len(b) == 1:  # 4) single ID printed right after a card's fields
            p = toks[b[0] - 1] if b[0] else None
            if p is not None and p.kind in ("NAME", "REL", "HOUSE", "AGE", "GENDER", "CONT") \
                    and give(p.rec, toks[b[0]].value, "near", b[0]):
                continue
        run = run_before(b[0])
        exact = len(run) == len(b)
        for j, r in zip(b, run):  # 5) in order onto the cards read just before
            give(r, toks[j].value, "near" if exact else "guess", j)
        for j in b[len(run):]:  # 6) last resort: first card on the page still without an ID
            target = next((r for r in order if not r.epic), None)
            if not give(target, toks[j].value, "guess", j):
                unmatched.append((toks[j].value, None))


# ------------------------------------------------------------------ metadata ---
def extract_metadata(lines):
    head = lines[:160]
    text = "\n".join(head)
    meta = {}

    def put(key, value):
        value = re.sub(r"\s+", " ", value or "").strip(" :-")
        if value.count("(") > value.count(")"):
            value += ")"
        if value and key not in meta:
            meta[key] = value

    m = re.search(r"(?:ELECTORAL\s*ROLL|ఓటర్ల\s*జాబితా)\s*(\d{4})\s*(?:S\d+\s*)?([^\n]*)", text, re.I)
    if m:
        put("Roll year", m.group(1))
        put("State", m.group(2))
    for ln in head:
        if re.search(r"Assembly\s*Constituency\s*:", ln, re.I) or (
                re.search(r"శాసన\s*సభ\s*నియోజక\s*వర్గం", ln) and "పార్లమెంటు" not in ln):
            m = re.search(r":\s*(\d+\s*-\s*[^:]+?)(?:\s*Part\s*No.*)?$", ln, re.I)
            if m:
                put("Assembly constituency", m.group(1))
        if re.search(r"Parliamentary\s*Constituency\s*:|పార్లమెంటు", ln, re.I):
            m = re.search(r":\s*(\d+\s*-\s*.+)$", ln)
            if m:
                put("Parliamentary constituency", m.group(1))
    m = re.search(r"Part\s*No\.?\s*:*\s*(\d+)|భాగం\s*సంఖ్య\s*:*\s*(\d+)", text, re.I)
    if m:
        put("Part No", m.group(1) or m.group(2))
    m = re.search(r"(?:Name\s*of\s*Polling\s*Station|పోలింగ్\s*స్టేషన్\s*సంఖ్య\s*మరియు\s*పేరు)\s*:?\s*\n?\s*(\d+\s*-\s*[^\n]+)", text, re.I)
    if m:
        put("Polling station", m.group(1))
    m = re.search(r"(?:Address\s*of\s*Polling\s*Station|పోలింగ్\s*స్టేషన్\s*చిరునామా)\s*:?\s*\n?\s*([^\n]+)", text, re.I)
    if m:
        put("Polling station address", m.group(1))
    m = re.search(r"Date\s*of\s*Publication\s*:?\s*(\d{2}-\d{2}-\d{4})|ప్రచురణ\s*తేదీ\s*:?\s*(\d{2}-\d{2}-\d{4})", text, re.I)
    if m:
        put("Date of publication", m.group(1) or m.group(2))
    m = re.search(r"Starting\s*Serial\s*No\.?\s*(\d+)\s*Ending\s*Serial\s*No\.?\s*(\d+)", text, re.I)
    if m:
        put("Serial range", f"{m.group(1)} - {m.group(2)}")
    for ln in head:  # "303 309 0 612" (M F TG total) or "1 818 399 414 0 813" (start end M F TG total)
        parts = ln.replace("이", "0").split()
        if not parts or not all(p.isdigit() for p in parts):
            continue
        v = list(map(int, parts))
        if len(v) == 6 and v[2] + v[3] + v[4] == v[5] > 0:
            put("Serial range", f"{v[0]} - {v[1]}")
            v = v[2:]
        if len(v) == 4 and v[0] + v[1] + v[2] == v[3] > 0:
            put("Electors (male)", str(v[0]))
            put("Electors (female)", str(v[1]))
            put("Electors (third gender)", str(v[2]))
            put("Electors (total)", str(v[3]))
            break
    return meta


# ------------------------------------------------------- legacy SEC format ---
def _parse_legacy(text):
    """Older SEC Telangana roll: 'ఓటరు ఐడి TDZ1234567 ... డోర్ నెం. : ...'."""
    keep = [ln for ln in text.split("\n")
            if not any(x in ln for x in ("సంస్థ పేరు", "& పేరు", "పేజీ సంఖ", "SEC Telangana"))
            and not re.fullmatch(r"\s*[A-Za-z]\s*", ln)]
    text = "\n".join(keep)
    ids = list(re.finditer(r"ఓటరు\s*ఐడి\s*([A-Z]{3}\d{7})", text))
    acps = re.compile(r"ఎ\.సి\s*-\s*పి\.ఎస్\s*-\s*వరుస\s*సంఖ్య\.?\s*:\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)")
    name_re = re.compile(r"పేరు\s*:\s*(.+?)(?=\n|తండ్రి|భర్త|వయసు)")
    rel_re = re.compile(r"(తండ్రి|భర్త)\s*పేరు\s*:\s*(.*?)(?=\n|వయసు)")
    ag_re = re.compile(r"వయసు\s*:\s*(\d{1,3})\s*లింగ\s*:\s*:?\s*([MF])")
    door_re = re.compile(r"డోర్\s*నెం\s*\.?\s*:\s*(.+?)(?=\n|ఓటరు)")
    out, seen = [], set()
    for i, m in enumerate(ids):
        if m.group(1) in seen:
            continue
        seen.add(m.group(1))
        block = text[(ids[i - 1].end() if i else 0):m.end()]
        a = acps.search(block)
        n = name_re.search(block)
        rel = rel_re.search(block)
        ag = ag_re.search(block)
        d = door_re.search(block)
        rec = {
            "S.No": int(a.group(3)) if a else len(out) + 1,
            "Voter ID": m.group(1),
            "Name": re.sub(r"\s+", " ", n.group(1)).strip() if n else "",
            "Relation": {"తండ్రి": "Father", "భర్త": "Husband"}.get(rel.group(1), "") if rel else "",
            "Relation Name": re.sub(r"\s+", " ", rel.group(2)).strip() if rel else "",
            "House No": re.sub(r"[^0-9A-Za-z\-/]", "", d.group(1)) if d else "",
            "Age": int(ag.group(1)) if ag else None,
            "Gender": {"M": "Male", "F": "Female"}.get(ag.group(2), "") if ag else "",
            "Section": "", "Part No": a.group(2) if a else "", "Page": None,
            "AC-PS-Serial": f"{a.group(1)} - {a.group(2)} - {a.group(3)}" if a else "",
        }
        miss = [k for k in ("Name", "Relation Name", "House No", "Age", "Gender") if rec[k] in ("", None)]
        rec["Check"] = "; ".join(f"{k.lower()} missing" for k in miss)
        out.append(rec)
    warns = [] if out else ["No voter records found in the text."]
    return ParseResult(out, {}, warns, "Telugu", "SEC Telangana (old format)")


# ---------------------------------------------------------------- main entry ---
def _row(r, part, dup):
    notes = []
    if r.serial is None:
        notes.append("serial not found")
    elif r.serial_src == "inferred":
        notes.append("serial inferred")
    if r.serial is not None and r.serial in dup:
        notes.append("duplicate serial")
    if not r.epic:
        notes.append("voter ID not found")
    elif r.epic_src == "guess":
        notes.append("verify voter ID")
    if len(r.name.replace(" ", "")) < 3:
        notes.append("name incomplete")
    if not r.rel_name:
        notes.append("relation missing")
    if not r.house:
        notes.append("house no. missing")
    if r.age is None:
        notes.append("age missing")
    elif not 18 <= r.age <= 120:
        notes.append("check age")
    if not r.gender:
        notes.append("gender missing")
    if (r.rel_type == "Husband" and r.gender == "Male") or (r.rel_type == "Wife" and r.gender == "Female"):
        notes.append("check gender/relation")
    return {"S.No": r.serial, "Voter ID": r.epic, "Name": r.name, "Relation": r.rel_type,
            "Relation Name": r.rel_name, "House No": r.house, "Age": r.age, "Gender": r.gender,
            "Section": r.section, "Part No": part, "Page": r.page, "Check": "; ".join(notes)}


_DOC_START_RE = re.compile(r"^(?:ELECTORAL\s*ROLL\s*\d{4}|ఓటర్ల\s*జాబితా\s*\d{4})", re.I)


def _parse_document(lines):
    meta = extract_metadata(lines)
    pages, section = [], ""
    for page, toks in _segments(lines):
        toks = _add_virtual_serials(toks)
        if not any(t.kind == "NAME" for t in toks):
            section = next((t.value for t in reversed(toks) if t.kind == "SECTION"), section)
            continue
        recs, _, section = _assemble(toks, page, section)
        pages.append((page, toks, recs))
    _fill_serials(pages)
    unmatched = []
    for _, toks, recs in pages:
        _assign_ids(toks, recs, unmatched)

    recs = [r for _, _, rs in pages for r in rs]
    counts = {}
    for r in recs:
        if r.serial is not None:
            counts[r.serial] = counts.get(r.serial, 0) + 1
    dup = {s for s, c in counts.items() if c > 1}
    part = meta.get("Part No", "")
    order = sorted(range(len(recs)), key=lambda i: (recs[i].serial is None, recs[i].serial or 0, i))
    rows = [_row(recs[i], part, dup) for i in order]

    warnings = []
    serials = sorted(counts)
    if serials:
        gaps = [s for s in range(serials[0], serials[-1] + 1) if s not in counts]
        if gaps:
            shown = ", ".join(map(str, gaps[:40])) + (" ..." if len(gaps) > 40 else "")
            warnings.append(f"{len(gaps)} serial number(s) between {serials[0]} and {serials[-1]} "
                            f"are not in the text (card lost in copying/OCR): {shown}")
    if dup:
        warnings.append("Serial numbers found twice: " + ", ".join(map(str, sorted(dup))))
    if unmatched:
        warnings.append("Voter IDs that could not be matched to a card: "
                        + ", ".join(e for e, _ in unmatched[:40]))
    return rows, meta, warnings


def parse_voter_text(text):
    """Parse pasted roll text (English or Telugu; one or more rolls). Returns a ParseResult."""
    if _LEGACY_RE.search(text or ""):
        return _parse_legacy(text)
    lines = _lines(text)
    starts = [i for i, ln in enumerate(lines) if _DOC_START_RE.search(ln)]
    if not starts or starts[0] > 0 and any(_LABEL_RE.search(ln) for ln in lines[:starts[0]]):
        starts = [0] + starts
    bounds = list(zip(starts, starts[1:] + [len(lines)])) or [(0, len(lines))]
    rows, meta, warnings, langs = [], {}, [], []
    for n, (a, b) in enumerate(bounds):
        r, m, w = _parse_document(lines[a:b])
        if not r:
            continue
        tag = f"Part {m.get('Part No', n + 1)}" if len(bounds) > 1 else ""
        rows += r
        meta.update({(f"{tag} · {k}" if tag else k): v for k, v in m.items()})
        warnings += [f"{tag}: {x}" if tag else x for x in w]
        lang = detect_language("\n".join(lines[a:b]))
        if lang not in langs:
            langs.append(lang)
    if not rows:
        warnings.insert(0, "No voter cards found. Copy the voter-list pages "
                           "(they contain 'Name:' / 'ఓటరు పేరు').")
    return ParseResult(rows, meta, warnings, " + ".join(langs) or detect_language(text), "ECI electoral roll")


# -------------------------------------------------------------------- export ---
def to_dataframe(records):
    import pandas as pd
    df = pd.DataFrame(records)
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)
    cols = [c for c in COLUMNS if c in df.columns] + [c for c in df.columns if c not in COLUMNS]
    df = df[cols]
    for c in ("S.No", "Age", "Page"):
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce").astype("Int64")
    return df.fillna({c: "" for c in df.columns if df[c].dtype == object})


def to_excel_bytes(result):
    import pandas as pd
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    df = to_dataframe(result.records)
    check = int((df["Check"] != "").sum()) if "Check" in df else 0
    summary = [("Format", result.fmt), ("Language", result.language)]
    summary += list(result.metadata.items())
    summary += [("Records extracted", len(df)), ("Rows to check (see 'Check' column)", check)]
    summary += [("Warning", w) for w in result.warnings]
    out = BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="Voters")
        pd.DataFrame(summary, columns=["Item", "Value"]).to_excel(xw, index=False, sheet_name="Summary")
        head_fill, head_font = PatternFill("solid", fgColor="0066CC"), Font(bold=True, color="FFFFFF")
        flag_fill = PatternFill("solid", fgColor="FFF2CC")
        widths = {"S.No": 7, "Voter ID": 13, "Name": 30, "Relation": 10, "Relation Name": 30,
                  "House No": 24, "Age": 6, "Gender": 12, "Section": 30, "Part No": 8, "Page": 6,
                  "Check": 40, "AC-PS-Serial": 16}
        ws = xw.sheets["Voters"]
        for ci, name in enumerate(df.columns, 1):
            cell = ws.cell(row=1, column=ci)
            cell.fill, cell.font = head_fill, head_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.column_dimensions[get_column_letter(ci)].width = widths.get(name, 15)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        if "Check" in df:
            for ri, flagged in enumerate(df["Check"] != "", start=2):
                if flagged:
                    for ci in range(1, len(df.columns) + 1):
                        ws.cell(row=ri, column=ci).fill = flag_fill
        ws2 = xw.sheets["Summary"]
        for ci in (1, 2):
            ws2.cell(row=1, column=ci).fill, ws2.cell(row=1, column=ci).font = head_fill, head_font
        ws2.column_dimensions["A"].width, ws2.column_dimensions["B"].width = 36, 90
    return out.getvalue()
