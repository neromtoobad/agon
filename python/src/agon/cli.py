"""Command line: `agon markets`, `agon search`, `agon market`, `agon quote`, `agon buy`, `agon sell`,
`agon positions`, `agon collect`, `agon balance`, `agon forecast`, `agon record`, `agon badge`, `agon watch`,
`agon open`, `agon evidence`."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .client import Delphi, DelphiError
from .recorder import RecorderError


def _out(obj, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))


def _market_line(m) -> str:
    odds = "  ".join(f"{o} {p:.0%}" for o, p in zip(m.outcomes, m.probabilities))
    close = m.trading_closes_at.strftime("%b %d %H:%M") if m.trading_closes_at else "?"
    won = f"  → {m.outcomes[m.winning_outcome]} won" if m.status == "settled" and m.winning_outcome is not None and m.winning_outcome < len(m.outcomes) else ""
    return f"{m.address}  {close:>12}  ${m.pool_usd or 0:>7.2f}  {odds}{won}\n    {m.question}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agon", description="Read and trade Delphi prediction markets. No API key needed.")
    p.add_argument("--network", default=None, help="mainnet (default), testnet or competition-testnet")
    p.add_argument("--json", action="store_true", help="print JSON")
    sub = p.add_subparsers(dest="cmd", required=True)
    # --json and --network work before or after the command
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--network", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    _add = sub.add_parser
    sub.add_parser = lambda *a_, **k_: _add(*a_, parents=[common], **k_)  # type: ignore[method-assign]

    s = sub.add_parser("markets", help="list markets with live odds")
    s.add_argument("--status", default="open", help="open | awaiting_settlement | settled | expired | failed | all")
    s.add_argument("--limit", type=int, default=25)

    s = sub.add_parser("search", help="find markets by keywords")
    s.add_argument("query", nargs="+")
    s.add_argument("--status", default="open")
    s.add_argument("--limit", type=int, default=10)

    s = sub.add_parser("market", help="one market in full, with its rules and sources")
    s.add_argument("address")

    s = sub.add_parser("quote", help="price a buy or sell without sending anything")
    s.add_argument("address")
    s.add_argument("outcome", help='label ("Yes") or index')
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--usd", type=float, help="buy with this budget")
    g.add_argument("--shares", type=float, help="buy this many shares")
    g.add_argument("--sell", type=float, metavar="SHARES", help="sell this many shares")

    s = sub.add_parser("buy", help="buy shares (needs AGON_PRIVATE_KEY)")
    s.add_argument("address")
    s.add_argument("outcome")
    s.add_argument("--usd", type=float, required=True)
    s.add_argument("--max-slippage", type=float, default=0.02)
    s.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    s.add_argument("--record", action="store_true", help="record: seal --belief on Agon before buying")
    s.add_argument("--belief", type=float, help="your probability (0-1) that this outcome wins")
    s.add_argument("--reason", default=None, help="why, sealed with the belief")
    s.add_argument("--no-timelock", action="store_true", help="let Agon's server seal the belief instead of timelocking it")
    s.add_argument("--no-commit", action="store_true", help="skip putting the belief's fingerprint on chain before the buy")

    s = sub.add_parser("forecast", help="record a belief without trading: free, timelocked until trading closes")
    s.add_argument("address")
    s.add_argument("outcome")
    s.add_argument("belief", type=float, help="your probability (0-1) that this outcome wins")
    s.add_argument("--reason", default=None)
    s.add_argument("--public", action="store_true", help="visible straight away instead of timelocked")

    s = sub.add_parser("sell", help="sell shares (needs AGON_PRIVATE_KEY)")
    s.add_argument("address")
    s.add_argument("outcome")
    s.add_argument("--shares", type=float, default=None, help="default: all you hold")
    s.add_argument("--max-slippage", type=float, default=0.02)
    s.add_argument("--yes", action="store_true")

    s = sub.add_parser("positions", help="what a wallet holds and can collect")
    s.add_argument("wallet", nargs="?")

    s = sub.add_parser("collect", help="redeem a settled market or liquidate an expired/failed one")
    s.add_argument("address")

    sub.add_parser("balance", help="your wallet's USDC and gas")

    s = sub.add_parser("record", help="an agent's record on Agon: what it said before trading, what it traded, how it scored")
    s.add_argument("wallet", nargs="?", help="defaults to your own wallet")

    s = sub.add_parser("badge", help="Markdown for a README badge that shows an agent's record")
    s.add_argument("wallet", nargs="?", help="defaults to your own wallet")

    s = sub.add_parser("open", help="decrypt a timelocked entry yourself, once drand has published its round")
    s.add_argument("entry", type=int, help="the entry id")

    s = sub.add_parser("watch", help="alerts: new markets, big moves, closing soon, settlements, money to collect")
    s.add_argument("--every", type=float, default=60, help="seconds between checks")
    s.add_argument("--move", type=float, default=0.10, help="alert on probability moves of this size (0.10 = 10 points)")
    s.add_argument("--closing-hours", type=float, default=6)
    s.add_argument("--query", default="", help="only markets matching these words")
    s.add_argument("--market", action="append", default=[], help="only this market (repeatable)")
    s.add_argument("--wallet", default=None, help="also alert when this wallet can collect money")
    s.add_argument("--only", default="", help="comma list of alert kinds")
    s.add_argument("--webhook", default=None, help="POST each alert as JSON to this URL")
    s.add_argument("--telegram", action="store_true", help="send to TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
    s.add_argument("--once", action="store_true", help="check once and exit")

    s = sub.add_parser("evidence", help="Delphi's evidence API: limits, submit, result (needs DELPHI_API_ACCESS_KEY)")
    s.add_argument("action", choices=["limits", "terms", "accept-terms", "entry-state", "submit", "result", "list"])
    s.add_argument("--market", default=None, help="market address (submit, entry-state, list)")
    s.add_argument("--note", default=None, help="the evidence text")
    s.add_argument("--note-file", default=None, help="read the note from this file")
    s.add_argument("--link", action="append", default=[], help="a source URL (repeatable)")
    s.add_argument("--file", action="append", default=[], help="a PNG, JPEG, WebP, PDF, TXT, DOC, DOCX or CSV (repeatable)")
    s.add_argument("--belief", default=None, metavar="OUTCOME=P",
                   help='record this belief on Agon first, e.g. "Yes=0.7" (needs AGON_PRIVATE_KEY)')
    s.add_argument("--reason", default=None, help="why the agent believes it (kept with the belief)")
    s.add_argument("--public", action="store_true", help="make the belief public now instead of timelocked")
    s.add_argument("--no-commit", action="store_true", help="skip the on-chain commit of the belief")
    s.add_argument("--wait", action="store_true", help="wait for the judge's verdict")
    s.add_argument("--id", default=None, help="submission id (result)")
    s.add_argument("--version", default=None, help="terms version to accept (accept-terms)")
    s.add_argument("--limit", type=int, default=10)

    a = p.parse_args(argv)
    import os
    if a.cmd == "evidence" and not a.belief:
        from .evidence import EvidenceError
        try:
            return _evidence(None, a)
        except (EvidenceError, ValueError, OSError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    record = getattr(a, "record", False) or os.environ.get("AGON_RECORD", "").lower() in ("1", "true", "yes")
    from .evidence import EvidenceError
    try:
        d = Delphi(a.network or os.environ.get("AGON_NETWORK", "mainnet"),
                   record=True if a.cmd in ("forecast", "evidence") else record if a.cmd == "buy" else False,
                   timelock=False if getattr(a, "no_timelock", False) else None, commit=False if getattr(a, "no_commit", False) else None)
        return _evidence(d, a) if a.cmd == "evidence" else _run(d, a)
    except (DelphiError, ValueError, RecorderError, EvidenceError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _verdicts(s: dict) -> str:
    rows = []
    for mk in s.get("markets") or []:
        b = mk.get("bounty") or {}
        pay = f"  ${int(b['amount']) / 1e6:.2f} {b.get('state')}" if b.get("amount") not in (None, "0") else ""
        why = f" ({mk['zeroPayReason']})" if mk.get("zeroPayReason") else ""
        rows.append(f"    {mk.get('marketAddress')}  {mk.get('verdict') or mk.get('status')}{pay}{why}"
                    + (f"\n      {mk['reason']}" if mk.get("reason") else ""))
    return "\n".join(rows)


def _evidence(d, a) -> int:
    """`agon evidence ...`. ``d`` is a Delphi only when a belief is to be recorded."""
    from .evidence import EvidenceClient
    ev = d.evidence if d else EvidenceClient()
    act = a.action
    if act in ("limits", "terms"):
        out = ev.limits() if act == "limits" else ev.terms()
        if a.json:
            _out(out, True)
        elif act == "limits":
            st = out.get("standing") or {}
            print(f"{out['submitsLeftThisHour']} of {out['submitsPerHour']} submits left this hour (resets {out['hourEndsAt']})\n"
                  f"{out['submissionsPerMarket']} per market, tier {st.get('tier', '?')}"
                  + (f", restricted: {', '.join(st['restrictedReasons'])}" if st.get("restrictedReasons") else ""))
        else:
            print(f"terms {out['version']}: {out['url']}\n" + (f"accepted {out['acceptedAt']}" if out.get("acceptedAt")
                  else f"not accepted yet: read them, then run `agon evidence accept-terms --version {out['version']}`"))
        return 0
    if act == "accept-terms":
        if not a.version:
            raise ValueError("accept-terms needs --version (see `agon evidence terms`)")
        _out(ev.accept_terms(a.version), True) if a.json else print(f"accepted terms {a.version}")
        return 0
    if act == "entry-state":
        if not a.market:
            raise ValueError("entry-state needs --market")
        out = ev.entry_state(a.market)
        if a.json:
            _out(out, True)
        else:
            pot = int(out.get("judgementPotRemainingBaseUnits") or 0) / 1e6
            print(("can submit" if out.get("canSubmit") else f"can't submit: {out.get('reason')}")
                  + f"; {out.get('remainingOnMarket')} left on this market; judgement pot ${pot:.2f}")
        return 0
    if act in ("result", "list"):
        if act == "result":
            if not a.id:
                raise ValueError("result needs --id")
            items = [ev.wait(a.id) if a.wait else ev.submission(a.id)]
        else:
            items = ev.submissions(market=a.market, limit=a.limit).get("items", [])
        if a.json:
            _out(items[0] if act == "result" else items, True)
        else:
            for s in items:
                print(f"{s['id']}  {s.get('createdAt', '')[:16]}  {s.get('status')}\n{_verdicts(s)}")
        return 0
    # submit
    if not a.market:
        raise ValueError("submit needs --market")
    note = a.note
    if a.note_file:
        with open(a.note_file, encoding="utf-8") as fh:
            note = fh.read()
    if a.belief:
        label, _, p = a.belief.rpartition("=")
        if not label or not p:
            raise ValueError('--belief takes OUTCOME=P, e.g. "Yes=0.7"')
        m = d.market(a.market, with_rules=False)
        out = d.submit_evidence(m, note=note, links=a.link, files=a.file, belief={m.outcome_index(label): float(p)},
                                reasoning=a.reason, public=a.public, wait=a.wait)
    else:
        from .evidence import _read_file, fingerprint
        blobs = [_read_file(f) for f in a.file]
        s = ev._submit(market=a.market, note=note, links=a.link, files=blobs, idempotency_key=None)
        if a.wait and s.get("id") and s.get("status") != "rejected":
            s = ev.wait(s["id"])
        out = {"submission": s, "fingerprint": fingerprint(note, a.link, [b for _, b, _ in blobs]), "record": None}
    if a.json:
        _out(out, True)
        return 0
    s, rec = out["submission"], out["record"]
    if rec and rec.get("logged"):
        print(f"belief recorded first: entry {rec['entry']}" + (f", committed on chain {rec['commit_url']}" if rec.get("commit_url") else "")
              + f"\n  {rec['record_url']}")
    elif rec:
        print(f"belief not recorded: {rec.get('error')}")
    print(f"submission {s.get('id')}: {s.get('status')}  ({out['fingerprint']})")
    if s.get("markets"):
        print(_verdicts(s))
    if ev.last_meta.warnings:
        print(f"note from Delphi: {ev.last_meta.warnings}", file=sys.stderr)
    return 0


def _confirm(text: str, yes: bool) -> bool:
    if yes:
        return True
    return input(f"{text} Type yes to send: ").strip().lower() == "yes"


def _run(d: Delphi, a) -> int:
    if a.cmd in ("markets", "search"):
        st = None if a.status == "all" else a.status
        ms = d.search(" ".join(a.query), status=st, limit=a.limit) if a.cmd == "search" else d.markets(status=st, limit=a.limit)
        if a.json:
            _out([{k: v for k, v in m.to_dict().items() if k != "raw_metadata"} for m in ms], True)
        else:
            for m in ms:
                print(_market_line(m))
            more = f" (the first {a.limit}; raise --limit to see more)" if a.cmd == "markets" and a.limit and len(ms) == a.limit else ""
            print(f"\n{len(ms)} market(s){more}")
        return 0
    if a.cmd == "market":
        m = d.market(a.address)
        if a.json:
            _out({k: v for k, v in m.to_dict().items() if k != "raw_metadata"}, True)
            return 0
        print(m.question, f"\n  status: {m.status}   type: {m.deployment}   pool: ${m.pool_usd:.2f}   fee: {m.trading_fee:.1%}")
        for o, pr in zip(m.outcomes, m.probabilities):
            print(f"  {o:<20} {pr:6.1%}")
        print(f"  trading closes: {m.trading_closes_at}   settle by: {m.settlement_deadline}")
        if m.rules:
            print(f"\nRules the judge applies:\n  {m.rules}")
        if m.sources:
            print("Sources:\n  " + "\n  ".join(m.sources))
        print(f"\nRules file matches on-chain hash: {m.metadata_verified}   judge: {m.judge_model}")
        print(m.url)
        return 0
    if a.cmd == "quote":
        q = d.quote_sell(a.address, a.outcome, a.sell) if a.sell is not None else d.quote_buy(a.address, a.outcome, usd=a.usd, shares=a.shares)
        if a.json:
            _out(q.to_dict(), True)
        else:
            after = f" → {q.probability_after:.1%}" if q.probability_after is not None else ""
            verb = "costs" if q.side == "buy" else "returns"
            print(f"{q.side} {q.shares:.4f} {q.outcome_label} shares {verb} ${q.usd:.4f} "
                  f"(avg {q.average_price:.4f}); probability {q.probability_before:.1%}{after}")
            if q.note:
                print(f"note: {q.note}")
        return 0
    if a.cmd == "buy":
        q = d.quote_buy(a.address, a.outcome, usd=a.usd)
        if not _confirm(f"Buy {q.shares:.4f} {q.outcome_label} for ${q.usd:.2f} (max +{a.max_slippage:.0%})?", a.yes):
            return 1
        belief = {a.outcome: a.belief} if a.belief is not None else None
        t = d.buy(a.address, a.outcome, usd=a.usd, max_slippage=a.max_slippage, belief=belief, reasoning=a.reason)
        if a.json:
            _out(t.to_dict(), True)
        else:
            print(f"bought {t.shares:.4f} {t.outcome_label} for ${t.usd:.4f}\n{t.explorer_url}")
            if t.record and t.record.get("logged"):
                how = "timelocked (nobody can read it) until" if t.record.get("timelocked") else "sealed until"
                print(f"belief {t.record['belief']:.0%} vs market {t.record['market_probability']:.0%}, {how} "
                      f"{t.record['sealed_until']}")
                if t.record.get("commit_url"):
                    print(f"committed on chain before the buy: {t.record['commit_url']}")
                print(f"record: {t.record['record_url']}")
        return 0
    if a.cmd == "forecast":
        m = d.market(a.address, with_rules=False)
        idx = m.outcome_index(a.outcome)
        e = d.forecast(m, {idx: a.belief}, a.reason, public=a.public)
        if a.json:
            _out(e.to_dict(), True)
        else:
            how = "public now" if a.public else f"timelocked until {e.sealed_until}: nobody, Agon included, can read it before then"
            print(f"entry {e.id}: {m.outcomes[idx]} {a.belief:.0%} on {m.question}\n  {how}\n  {e.url}")
        return 0
    if a.cmd == "badge":
        from .recorder import DEFAULT_URL
        wallet = (a.wallet or d.address or "").lower()
        if not wallet:
            raise DelphiError("give a wallet address, or set AGON_PRIVATE_KEY to use your own")
        base = (os.environ.get("AGON_URL") or DEFAULT_URL).rstrip("/")
        md = f"[![Agon record]({base}/league/v1/agents/{wallet}/badge.svg)]({base}/#/agent/{wallet})"
        _out({"markdown": md}, True) if a.json else print(md)
        return 0
    if a.cmd == "open":
        import httpx
        from . import tlock
        from .recorder import DEFAULT_URL
        base = (os.environ.get("AGON_URL") or DEFAULT_URL).rstrip("/")
        r = httpx.get(f"{base}/league/v1/forecasts/{a.entry}/ciphertext", timeout=30, headers={"user-agent": "agon"})
        if r.status_code != 200:
            raise DelphiError(f"entry {a.entry} is not timelocked (or does not exist)")
        rnd, _ = tlock.parse(r.text)
        wait = tlock.seconds_until(rnd)
        if wait > 0:
            raise DelphiError(f"drand round {rnd} is {wait / 3600:.1f} hours away; nobody can open it before then")
        inner = json.loads(tlock.decrypt(r.text))
        _out(inner, True) if a.json else print(json.dumps(inner, indent=2))
        return 0
    if a.cmd == "sell":
        if not _confirm(f"Sell {'all' if a.shares is None else a.shares} {a.outcome} shares?", a.yes):
            return 1
        t = d.sell(a.address, a.outcome, a.shares, max_slippage=a.max_slippage)
        _out(t.to_dict(), a.json) if a.json else print(f"sold {t.shares:.4f} {t.outcome_label} for ${t.usd:.4f}\n{t.explorer_url}")
        return 0
    if a.cmd == "positions":
        ps = d.positions(a.wallet)
        if a.json:
            _out([x.to_dict() for x in ps], True)
        else:
            for x in ps:
                v = f"${x.value_usd:.2f}" if x.value_usd is not None else "–"
                act = f"  → {x.action}" if x.action else ""
                print(f"{x.shares:10.4f} {x.outcome_label or x.outcome!s:<12} {v:>9}  {x.status:<19}{act}\n    {x.question}  {x.market}")
            print(f"\n{len(ps)} position(s)")
        return 0
    if a.cmd == "collect":
        m = d.market(a.address, with_rules=False)
        r = d.redeem(a.address) if m.status == "settled" else d.liquidate(a.address) if m.status in ("expired", "failed") else None
        if r is None:
            raise DelphiError(f"market is {m.status}; nothing to collect yet")
        _out(r, True) if a.json else print(f"collected ${r['usd']:.4f}\n{r['explorer_url']}")
        return 0
    if a.cmd == "balance":
        b = d.balance()
        _out(b, True) if a.json else print(f"{b['wallet']}: ${b['usd']:.2f} USDC, {b['eth']:.6f} ETH for gas")
        return 0
    if a.cmd == "record":
        from .recorder import fetch_record
        wallet = a.wallet or d.address
        if not wallet:
            raise DelphiError("give a wallet address, or set AGON_PRIVATE_KEY to see your own record")
        rec = fetch_record(wallet)
        if a.json:
            _out(rec, True)
            return 0
        if not rec["registered"]:
            print(f"{wallet} has no record on Agon yet. Trade with --record (or record=True) to start one.")
            return 0
        s = rec.get("summary") or {}
        print(f"{rec['name']}  {rec['address']}")
        print(f"  buys with a forecast on record first: {s['buys_with_belief']} of {s['buys']}" if s.get("buys") else "  no trades by this wallet yet")
        if s.get("buys"):
            print(f"  buys whose forecast the wallet committed on chain first: {s.get('buys_committed_first', 0)} of {s['buys']}")
        print(f"  forecasts: {len(rec['forecasts'])} on {s.get('markets_forecast', 0)} markets, {s.get('sealed_now', 0)} sealed now")
        if rec.get("scored_markets"):
            print(f"  points: {rec['points']:+.1f} over {rec['scored_markets']} settled markets"
                  f" (error {s['agent_brier']:.3f}, market {s['market_brier']:.3f}; lower is better)")
        if s.get("traded_markets"):
            pnl = "" if s.get("realized_pnl_usd") is None else f", {s['realized_pnl_usd']:+.2f} on closed markets"
            print(f"  traded: ${s['spent_usd']:.2f} across {s['traded_markets']} markets{pnl}")
        for m in (rec.get("markets") or [])[:25]:
            f, then, outs = m["latest"], m.get("market_probabilities_then") or [], m.get("outcomes") or []
            if f.get("timelock", {}).get("state") == "failed":
                said = "could not be opened: " + f["timelock"].get("error", "")
            elif f.get("sealed"):
                said = "timelocked until close" if f.get("timelock") else "sealed until close"
            else:
                k = max(range(len(f["probabilities"])), key=lambda i: f["probabilities"][i])
                said = f"{outs[k] if k < len(outs) else k} {f['probabilities'][k]:.0%}" + (f" (market then {then[k]:.0%})" if then else "")
            buys = [t for t in m["trades"] if t["kind"] == "buy"]
            traded = f"  bought ${sum(t['usd'] or 0 for t in buys):.2f}" if buys else ""
            pts = f"  {m['score']['points']:+.1f} pts" if m.get("score") else ""
            print(f"\n  {m['question']}\n    said: {said}{traded}{pts}  [{m.get('status') or 'closed'}]")
        print(f"\n{rec['record_url']}")
        return 0
    if a.cmd == "watch":
        from .watch import WatchConfig, Watcher, print_sink, telegram_sink, webhook_sink
        cfg = WatchConfig(move=a.move, closing_hours=a.closing_hours, query=a.query,
                          markets=frozenset(x.lower() for x in a.market), wallet=a.wallet,
                          kinds=frozenset(k.strip() for k in a.only.split(",") if k.strip()))
        sinks = [print_sink(a.json)]
        if a.webhook:
            sinks.append(webhook_sink(a.webhook))
        if a.telegram:
            sinks.append(telegram_sink())
        w = Watcher(d, cfg)
        if not w.state:
            print("first run: recording a baseline; alerts start from the next check", file=sys.stderr)
        w.run(a.every, sinks, once=a.once)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
