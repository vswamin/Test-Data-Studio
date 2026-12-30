"""Export a read-only diagnostic query from a supported STTM profile."""
import argparse
from datetime import date
from pathlib import Path
import re

TEMPLATES = Path(__file__).with_name("sql")
MOBILE_DECISIONS = (
    "LOAD", "ACCOUNT_STATUS", "KYC", "CONNECTION_TYPE", "REGION_JOIN", "PLAN_JOIN",
    "PLAN_ACTIVE", "PLAN_DATE", "DND_EXCLUSION", "NO_RULE_MATCH_CANDIDATE", "DISCOUNT_CONFLICT",
)
REVENUE_DECISIONS = (
    "LOAD", "ORDER_STATUS", "ORDER_DATE", "ITEM_JOIN", "NULL_ORDER_LINE_KEY", "GIFT_CARD",
    "ITEM_QUANTITY", "DEDUP_TIE_UNRESOLVED", "CURRENCY_UNRESOLVED", "QUARANTINE_DQ01",
    "PRODUCT_TYPE_UNRESOLVED", "HOLD_UNSHIPPED", "LOAD_WARN_DQ02", "LOAD_INFO_DQ03",
    "CUSTOMER_FILTER", "PRODUCT_FILTER", "FX_FILTER", "RETURN_FILTER",
)


def literal(value, dialect):
    if any(ord(character) < 32 for character in value):
        raise ValueError("Values cannot contain control characters.")
    if dialect == "snowflake":
        value = value.replace("\\", "\\\\")
    prefix = "N" if dialect == "sqlserver" else ""
    return prefix + "'" + value.replace("'", "''") + "'"


def date_expression(value):
    return "CAST('" + value.isoformat() + "' AS DATE)"


def render(args):
    scope = []
    if args.key is not None:
        key_column = "s.MSISDN" if args.mapping == "mobile" else "o.ORDER_ID"
        scope.append(f"{key_column} = {literal(args.key, args.dialect)}")
    if args.mapping == "revenue" and args.from_date:
        scope.extend([
            f"o.ORDER_DATE >= {date_expression(args.from_date)}",
            f"o.ORDER_DATE < DATEADD(day, 1, {date_expression(args.to_date)})",
        ])
    decision = "1 = 1"
    if args.decision:
        column = "DECISION" if args.mapping == "mobile" else "DECISION_" + args.interpretation.upper()
        decision = f"{column} = {literal(args.decision, args.dialect)}"
    replacements = {
        "driver": " AND ".join(scope) or "1 = 1",
        "decision": decision,
        "top": f"TOP ({args.limit}) " if args.dialect == "sqlserver" else "",
        "limit": f"LIMIT {args.limit}" if args.dialect == "snowflake" else "",
    }
    if args.mapping == "mobile":
        replacements.update(as_of=date_expression(args.as_of), week=str(args.week))
    template = (TEMPLATES / f"{args.mapping}.sql").read_text(encoding="utf-8")
    sql = re.sub(r"@([a-z_]+)@", lambda match: replacements[match[1]], template)
    return f"-- Dialect: {args.dialect}. Review source object names and documented assumptions.\n" + sql


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mapping", choices=("mobile", "revenue"))
    parser.add_argument("--dialect", choices=("snowflake", "sqlserver"), required=True)
    parser.add_argument("--key", help="Raw MSISDN or ORDER_ID.")
    parser.add_argument("--decision", help="Optional decision to find. Use --list-decisions to see values.")
    parser.add_argument("--interpretation", choices=("on", "where"), default="on")
    parser.add_argument("--as-of", type=date.fromisoformat, help="Required mobile batch date.")
    parser.add_argument("--week", type=int, help="Required integer mobile batch week key.")
    parser.add_argument("--from-date", type=date.fromisoformat, help="Revenue scan start, inclusive.")
    parser.add_argument("--to-date", type=date.fromisoformat, help="Revenue scan end, inclusive.")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--list-decisions", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    decisions = MOBILE_DECISIONS if args.mapping == "mobile" else REVENUE_DECISIONS
    if args.list_decisions:
        print("\n".join(decisions))
        return
    if args.decision and args.decision not in decisions:
        parser.error("Unknown decision. Use --list-decisions.")
    if not 1 <= args.limit <= 10000:
        parser.error("--limit must be between 1 and 10000.")
    if args.mapping == "mobile":
        if args.as_of is None or args.week is None or args.week <= 0:
            parser.error("Mobile requires --as-of and a positive --week.")
        if args.from_date or args.to_date:
            parser.error("Revenue date-window arguments do not apply to mobile.")
        if args.key is None and args.decision is None:
            parser.error("Specify a raw --key or a --decision.")
    else:
        if args.as_of or args.week is not None:
            parser.error("Mobile batch arguments do not apply to revenue.")
        if bool(args.from_date) != bool(args.to_date):
            parser.error("Specify both --from-date and --to-date.")
        if args.from_date and args.from_date > args.to_date:
            parser.error("The revenue date window is reversed.")
        if args.key is None and not args.from_date:
            parser.error("Specify --key or a bounded revenue date window.")
    try:
        sql = render(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(sql, encoding="utf-8")
    else:
        print(sql, end="")


if __name__ == "__main__":
    main()