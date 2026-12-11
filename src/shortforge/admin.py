"""Operator commands. A CLI rather than an admin API: there is nothing for the internet to attack.

    docker compose exec api shortforge-admin --help
    kubectl -n shortforge exec deploy/api -- shortforge-admin --help
"""
import argparse
import getpass
import sys
from datetime import timedelta

from sqlalchemy import func, select

from . import audit, budget
from .coordination import flag, set_flag
from .db import SCOPES, ApiKey, Cost, Job, Tenant, migrate, new_id, now, session
from .plans import PLANS
from .security import hash_key, new_api_key

ACTOR = f"admin:{getpass.getuser() if sys.stdin.isatty() else 'cli'}"


def _tenant(s, name: str) -> Tenant:
    t = s.scalar(select(Tenant).where(Tenant.name == name))
    if t is None:
        sys.exit(f"no tenant called {name!r}")
    return t


def _issue(s, t: Tenant, name: str, scopes: list[str], days: int | None) -> str:
    secret = new_api_key()
    k = ApiKey(id=new_id(), tenant_id=t.id, name=name, key_hash=hash_key(secret), scopes=scopes,
               expires_at=now() + timedelta(days=days) if days else None)
    s.add(k)
    audit.record(s, tenant=t.id, actor=ACTOR, action="key.created", target=k.id, name=name, scopes=scopes)
    return f"{secret}\n(key id {k.id}; shown once, store it now)"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="shortforge-admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="create a customer and their first key")
    a.add_argument("name")
    a.add_argument("--plan", choices=PLANS, default="free")
    a = sub.add_parser("plan", help="move a customer to another plan")
    a.add_argument("name")
    a.add_argument("plan", choices=PLANS)
    for c, h in (("suspend", "block a customer"), ("resume", "unblock a customer")):
        sub.add_parser(c, help=h).add_argument("name")
    a = sub.add_parser("key", help="issue a key; for AI agents use --scopes read,write")
    a.add_argument("name")
    a.add_argument("--label", default="key")
    a.add_argument("--scopes", default=",".join(SCOPES))
    a.add_argument("--days", type=int)
    sub.add_parser("revoke", help="revoke a key").add_argument("key_id")
    sub.add_parser("pause", help="EMERGENCY STOP: no new jobs, approvals or purchases").add_argument("reason")
    sub.add_parser("unpause", help="allow spending again")
    sub.add_parser("migrate", help="update the database schema; needs the database owner's login")
    sub.add_parser("list", help="customers, plans and spend")
    a = sub.add_parser("costs", help="spend, all customers")
    a.add_argument("--by", choices=["flow", "tenant", "day", "kind"], default="flow")
    sub.add_parser("verify-audit", help="check the audit log for tampering")
    x = ap.parse_args(argv)
    if x.cmd == "migrate":
        migrate()
        print("database is up to date")
        return

    with session() as s:
        match x.cmd:
            case "add":
                t = Tenant(id=new_id(), name=x.name, plan=x.plan)
                s.add(t)
                s.flush()
                audit.record(s, tenant=t.id, actor=ACTOR, action="tenant.created", target=t.id, plan=x.plan)
                print(_issue(s, t, "first", list(SCOPES), None))
            case "plan" | "suspend" | "resume":
                t = _tenant(s, x.name)
                if x.cmd == "plan":
                    t.plan = x.plan
                else:
                    t.status = "suspended" if x.cmd == "suspend" else "active"
                audit.record(s, tenant=t.id, actor=ACTOR, action=f"tenant.{x.cmd}", target=t.id,
                             plan=t.plan, status=t.status)
                print(f"{t.name}: {t.plan}, {t.status}")
            case "key":
                scopes = x.scopes.split(",")
                if bad := set(scopes) - set(SCOPES):
                    sys.exit(f"unknown scopes: {', '.join(bad)}")
                print(_issue(s, _tenant(s, x.name), x.label, scopes, x.days))
            case "revoke":
                k = s.get(ApiKey, x.key_id) or sys.exit("no such key")
                k.revoked_at = now()
                audit.record(s, tenant=k.tenant_id, actor=ACTOR, action="key.revoked", target=k.id)
                print("revoked")
            case "pause" | "unpause":
                set_flag(s, budget.PAUSED, x.reason[:200] if x.cmd == "pause" else None)
                audit.record(s, tenant="platform", actor=ACTOR, action=f"spending.{x.cmd}", target="platform",
                             reason=getattr(x, "reason", ""))
                print("spending", "PAUSED" if x.cmd == "pause" else "allowed")
            case "list":
                if why := flag(s, budget.PAUSED):
                    print(f"SPENDING IS PAUSED: {why}\n")
                for t in s.scalars(select(Tenant).order_by(Tenant.created_at)):
                    n = s.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == t.id))
                    usd = s.scalar(select(func.coalesce(func.sum(Cost.usd), 0)).where(Cost.tenant_id == t.id))
                    print(f"{t.name:<24} {t.plan:<6} {t.status:<10} {n:>5} jobs  ${usd:.2f}")
            case "costs":
                for r in budget.breakdown(s, x.by):
                    print(f"{r[x.by]:<34} ${r['usd']:>10.4f}  {r['entries']:>5} entries")
            case "verify-audit":
                ok, n = audit.verify(s)
                print(f"intact: {n} events" if ok else f"TAMPERED at event {n}")
                if not ok:
                    sys.exit(1)


def cli() -> None:
    import structlog
    # Keep logs off stdout, so a new key can be piped safely.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))
    main()


if __name__ == "__main__":
    cli()
