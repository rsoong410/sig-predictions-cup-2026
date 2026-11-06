"""10-07 14:1x orders A40: Alaska's election summary PDF (ElectionSummaryReportRPT.pdf) -> per-race votes, for the results
poller (Source fmt "ak_pdf"). The parse is A27's (tools/ak_shadow.py, 10-06/07: it read every version of 26REAA - 33
contests, 80 candidate rows, nothing missed), the state's 2026 layout. It needs PyMuPDF (fitz) where it runs: the
server's venv does not have it (10-07) - until it is installed the source records its bodies and parses nothing."""
from __future__ import annotations

import re

HEADER = r"state of alaska|\belection\b|\bresults\b|\breport\b|\bofficial\b|\bunofficial\b"  # (the report's title lines)
NUM = re.compile(r"^-?\d[\d,]*$")


def pdf_rows(body: bytes) -> list[tuple[int, list[tuple[float, str]]]]:
    """Each page's words grouped into rows by their height on the page (PyMuPDF): [(page, [(x centre, word), ...])]."""
    import fitz  # PyMuPDF

    out = []
    doc = fitz.open(stream=body, filetype="pdf")
    for pno, page in enumerate(doc):
        ws = sorted(page.get_text("words"), key=lambda w: ((w[1] + w[3]) / 2.0, w[0]))
        cur: list = []
        yc0 = None
        for w in ws:
            yc = (w[1] + w[3]) / 2.0
            if yc0 is not None and abs(yc - yc0) > 3.0:
                out.append((pno, sorted(((x[0] + x[2]) / 2.0, x[4]) for x in cur)))
                cur = []
            if not cur:
                yc0 = yc
            cur.append(w)
        if cur:
            out.append((pno, sorted(((x[0] + x[2]) / 2.0, x[4]) for x in cur)))
    return out


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def parse_summary(body: bytes) -> dict:
    """The summary PDF -> per-race votes. The state's 2026 layout (read at 20:08 on 10-06), each contest a block:
        <title, e.g. 'REAA 2-1, Seat B'>
        Precincts Reported: x of y (pct)
        Total / Times Cast  cast / registered  pct
        Candidate  Party  Total                       (the table's header: column x positions)
        <name>  [party]  <votes>  <pct or N/A>        (a long name wraps: its first line, then the numbers, then the rest)
        Write-in  <votes>  <pct>
        Total Votes  <votes>
    and on page 1 the report's own 'Precincts Reported' and 'Voters Cast'. Returns {"contests": [{contest, candidates:
    [{name, party, votes}], total, reporting, cast, registered}], "reporting", "voters", "missed": rows with numbers the
    adapter could not place, "rows", "final"} (final: every precinct reported)."""
    rows = pdf_rows(body)
    contests: list[dict] = []
    missed: list[str] = []
    cur: dict | None = None
    prev_text = ""
    section = False  # (inside a contest's candidate rows)
    col = {"party": 162.0, "total": 261.0}
    pend: list[str] = []
    last_kind = ""
    rep_all = voters = None
    for pno, ws in rows:
        toks = [w for _, w in ws]
        text = " ".join(toks)
        low = text.lower()
        if re.search(r"page:?\s*\d+\s*of\s*\d+", low) or re.match(r"^\d{1,2}/\d{1,2}/\d{4}", text):
            continue  # (the page's header)
        m = re.search(r"precincts reported:?\s*([\d,]+)\s*of\s*([\d,]+)", low)
        if m:
            rp = f"{_num(m.group(1)):.0f} of {_num(m.group(2)):.0f}"
            if prev_text and not re.search(HEADER, prev_text, flags=re.I) and not prev_text.lower().startswith(
                    ("precincts", "voters cast")):
                cur = {"contest": prev_text, "candidates": [], "total": None, "reporting": rp, "cast": None,
                       "registered": None, "page": pno + 1}
                contests.append(cur)
                section, pend, last_kind = False, [], ""
            elif rep_all is None:
                rep_all = rp
            prev_text = text
            continue
        m = re.search(r"voters cast:?\s*([\d,]+)\s*of\s*([\d,]+)", low)
        if m:
            voters = f"{_num(m.group(1)):.0f} of {_num(m.group(2)):.0f}"
            prev_text = text
            continue
        m = re.match(r"times cast\s+([\d,]+)\s*/\s*([\d,]+)", low)
        if m and cur is not None:
            cur["cast"], cur["registered"] = _num(m.group(1)), _num(m.group(2))
            prev_text = text
            continue
        if low in ("total",):
            prev_text = text
            continue
        if low.startswith("candidate") and "total" in low:
            for x, w in ws:
                if w.lower() == "party":
                    col["party"] = x
                elif w.lower() == "total":
                    col["total"] = x
            section, pend, last_kind = True, [], "header"
            prev_text = text
            continue
        if low.startswith("total votes"):
            nums = [(x, t) for x, t in ws if NUM.match(t)]
            if cur is not None and nums:
                cur["total"] = _num(min(nums, key=lambda z: abs(z[0] - col["total"]))[1])
            section, pend, last_kind = False, [], ""
            prev_text = text
            continue
        if section and cur is not None:
            cut = col["party"] + 0.5 * (col["total"] - col["party"])  # (names left of the party column's middle)
            name_w = [t for x, t in ws if x < col["party"] - 10]
            party_w = [t for x, t in ws if col["party"] - 10 <= x < cut and not NUM.match(t)]
            nums = [(x, t) for x, t in ws if x >= cut and NUM.match(t)]
            if nums:
                votes = _num(min(nums, key=lambda z: abs(z[0] - col["total"]))[1])
                name = " ".join(pend + name_w).strip()
                if "write-in" in name.lower():
                    name = "Write-in"
                if name:
                    cur["candidates"].append({"name": name, "party": " ".join(party_w), "votes": votes})
                else:
                    missed.append(f"p{pno + 1}: {text} (numbers with no name, {cur['contest']})")
                pend = []
                last_kind = "numbers" if not name_w else "full"
            elif name_w:
                if last_kind == "numbers" and cur["candidates"]:
                    cur["candidates"][-1]["name"] += " " + " ".join(name_w)  # (the rest of a wrapped name)
                    last_kind = "cont"
                else:
                    pend.extend(name_w)
                    last_kind = "name"
            prev_text = text
            continue
        if cur is not None and any(NUM.match(t) for t in toks) and not re.search(HEADER, text, flags=re.I):
            missed.append(f"p{pno + 1}: {text}")  # (a row with numbers outside the layout; the next title is taken out below)
        prev_text = text
    titles = {c_["contest"] for c_ in contests}
    missed = [m_ for m_ in missed if m_.split(": ", 1)[-1] not in titles]
    for c_ in contests:
        s_ = sum(x["votes"] for x in c_["candidates"])
        c_["sum_ok"] = None if c_["total"] is None else abs(s_ - c_["total"]) < 0.5
        if not c_["candidates"]:
            missed.append(f"contest with no candidate rows: {c_['contest']}")
    fin = False
    if rep_all:
        a_, b_ = rep_all.split(" of ")
        fin = a_ == b_ and float(b_) > 0
    return {"contests": contests, "reporting": rep_all, "voters": voters, "missed": missed, "rows": len(rows), "final": fin}


def rows(body: bytes) -> list[dict]:
    """The summary PDF -> rows for enr.rows: one a candidate, with its contest's precincts reported and in all."""
    out = []
    for c in parse_summary(body)["contests"]:
        rep = tot = None
        if c.get("reporting"):
            a_, b_ = c["reporting"].split(" of ")
            rep, tot = float(a_), float(b_)
        for x in c["candidates"]:
            out.append({"contest": c["contest"], "candidate": x["name"], "party": x.get("party") or "", "votes": x["votes"],
                        "reporting": rep, "total": tot or None})
    return out
