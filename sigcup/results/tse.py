"""Election night rehearsal on a live public count (10-04 phase 4c; branch only): Brazil's Tribunal Superior Eleitoral.

Brazil's 2026 general election: first round Sunday 4 October 2026 (polls close 17:00 BRT = 15:00 CT), and, where no
candidate takes half of the valid votes, the runoff on Sunday 25 October 2026 - a live, fast, public, machine-readable
count before 3 November. The TSE publishes each contest's totals as JSON on its results site (resultados.tse.jus.br,
the "dados simplificados" files: per candidate the number, name and votes, and the share of polling sections counted),
refreshed every few seconds through the count. tse_obs() turns one such file into a ResultObs with the two leading
candidates as the two "parties" (a pseudo race PRES:BR: candidate A as "D", candidate B as "R"), so the rehearsal runs
the same pipeline as the US night: page -> observation -> projection -> call level -> shadow actions.

The file's URL (election code) comes from the TSE's own configuration file for the election (its "ele-c" config lists
the elections and their codes) - read it on the day (results_url); field names are read tolerantly (2022's files:
"cand" with "n", "nm", "vap"; "pst" the share of sections totalized as "99,87"; 2026's: carg > agr > par > cand, the
sections under "s"). 2026, read on 10-04: the federal election is 6257 (first round), its runoff 6258."""
from __future__ import annotations

import json
from typing import Any

from .enr import ResultObs

RACE = "PRES:BR"


def _num(x: Any) -> float:
    if x is None:
        return 0.0
    s = str(x).strip().replace(".", "").replace(",", ".") if isinstance(x, str) and "," in str(x) else str(x).strip()
    try:
        return float(s)
    except ValueError:
        return 0.0


def decode(body: bytes | str) -> str:
    """A TSE results body as JSON text: the plain .json file as it is; the signed twin the TSE's own page reads (.jws, a
    compact JWS: header.payload.signature) -> its payload, base64url-decoded (the signature is not checked: the file
    comes from the TSE's own host over TLS)."""
    import base64

    t = (body if isinstance(body, str) else body.decode("utf-8-sig")).strip()
    if t.startswith("{"):
        return t
    parts = t.split(".")
    if len(parts) != 3:
        raise ValueError("neither JSON nor a compact JWS")
    pl = parts[1]
    return base64.urlsafe_b64decode(pl + "=" * (-len(pl) % 4)).decode("utf-8-sig").strip()


def candidates(d: dict) -> list[dict]:
    """The candidate rows of a TSE results file. 2022's simplified file: a top-level "cand" list. 2024 and 2026 (verified
    on the 2026 presidential file on 10-04): carg[] > agr[] > par[] > cand[], each candidate with "n", "nm" / "nmu" and
    "vap" (its running mate under "vs" carries no votes and is skipped)."""
    flat = d.get("cand") or d.get("candidatos")
    if flat:
        return list(flat)
    out: list[dict] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            if ("vap" in x or "votos" in x) and ("n" in x or "sqcand" in x):
                out.append(x)
                return
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(d.get("carg") or [])
    return out


def results_url(config: dict, year: str = "2026", turno: int = 1, cargo: str = "1",
                base: str = "https://resultados.tse.jus.br/oficial") -> str | None:
    """The national results file of a federal election from the TSE's own config (comum/config/ele-c.json): the cycle
    ele<year>, the election whose contests include `cargo` ("1" = Presidente) - its code for the first round (turno 1) or
    its runoff's code (cdt2, turno 2) - as <base>/<cycle>/<code>/dados/br/br-c<cargo:04>-e<code:06>-u.json. None when the
    config lists no such election (or no runoff code)."""
    for pl in config.get("pl") or []:
        if str(pl.get("c")) != f"ele{year}":
            continue
        for e in pl.get("e") or []:
            cps = {str(cp.get("cd")) for ab in (e.get("abr") or []) for cp in (ab.get("cp") or [])}
            if cargo not in cps:
                continue
            code = str(e.get("cd") or "") if turno == 1 else str(e.get("cdt2") or "")
            if not code:
                return None
            return f"{base}/ele{year}/{int(code)}/dados/br/br-c{int(cargo):04d}-e{int(code):06d}-u.json"
    return None


def tse_obs(body: bytes | str | dict, ts: float, pair: tuple[str, str] | None = None) -> ResultObs | None:
    """One TSE results file -> the race's observation: votes of the two leading candidates (or of `pair`, by number),
    the rest as other, and the share of sections counted (0-1)."""
    d = body if isinstance(body, dict) else json.loads(body if isinstance(body, str) else body.decode("utf-8-sig"))
    cands = candidates(d)
    rows = []
    for c in cands:
        rows.append((str(c.get("n") or c.get("numero") or c.get("sqcand") or ""),
                     str(c.get("nmu") or c.get("nm") or c.get("nome") or ""),
                     _num(c.get("vap") if c.get("vap") is not None else c.get("votos"))))
    if len(rows) < 2:
        return None
    rows.sort(key=lambda r: -r[2])
    if pair is not None:
        a = next((r for r in rows if r[0] == pair[0]), None)
        b = next((r for r in rows if r[0] == pair[1]), None)
        if a is None or b is None:
            return None
    else:
        a, b = rows[0], rows[1]
    other = sum(r[2] for r in rows if r not in (a, b))
    sec = d.get("s") if isinstance(d.get("s"), dict) else {}  # (2026: the sections block)
    pst = d.get("pst") if d.get("pst") is not None else (sec.get("pst") if sec.get("pst") is not None else d.get("pesi"))
    rep = _num(pst) / 100.0 if pst is not None else None
    return ResultObs(RACE, ts, "official:tse", a[2], b[2], other, rep)


# 10-11 11:0x-b item 3 (the owner's answers, REPORT_E_OWNER_10-11 section 3): the list-form recorder's channel 2 - the 27
# state files (26 states and DF) plus "zz" (abroad), each `.../dados/{uf}/{uf}-c0001-e<code>-u.json`, summed
UFS = ("ac", "al", "am", "ap", "ba", "ce", "df", "es", "go", "ma", "mg", "ms", "mt", "pa", "pb", "pe", "pi", "pr", "rj", "rn",
       "ro", "rr", "rs", "sc", "se", "sp", "to", "zz")


def state_url(national_url: str, uf: str) -> str:
    """The state (or "zz", abroad) results file of the same election and contest as a national one (.json or .jws):
    .../dados/br/br-c0001-e006258-u.json -> .../dados/sp/sp-c0001-e006258-u.json."""
    if "/dados/br/br-" not in national_url:
        raise ValueError(f"not a national results file: {national_url}")
    return national_url.replace("/dados/br/br-", f"/dados/{uf}/{uf}-")


def sum_states(bodies: dict[str, bytes | str | dict], ts: float, pair: tuple[str, str]) -> ResultObs | None:
    """Channel 2: the state files summed into the race's observation - the votes of `pair` (the two candidates, by number,
    as the national file names them) and of the rest, over every state file given; the share counted is the sections
    totalized over the sections in all ("s": {"st", "ts"}), or None where a file gives no sections. None without a file."""
    a = b = other = 0.0
    st = tot = 0.0
    sec_ok = True
    n = 0
    for _uf, body in sorted(bodies.items()):
        d = body if isinstance(body, dict) else json.loads(decode(body))
        rows = {str(c.get("n") or c.get("numero") or c.get("sqcand") or ""): _num(c.get("vap") if c.get("vap") is not None
                                                                                   else c.get("votos"))
                for c in candidates(d)}
        if not rows:
            continue
        n += 1
        a += rows.get(pair[0], 0.0)
        b += rows.get(pair[1], 0.0)
        other += sum(v for k, v in rows.items() if k not in pair)
        sec = d.get("s") if isinstance(d.get("s"), dict) else {}
        if sec.get("ts") is not None and sec.get("st") is not None:
            tot += _num(sec.get("ts"))
            st += _num(sec.get("st"))
        else:
            sec_ok = False
    if n == 0:
        return None
    rep = (st / tot) if (sec_ok and tot > 0) else None
    return ResultObs(RACE, ts, "official:tse-states", a, b, other, rep)
