"""Generate isolated synthetic fixtures and verify STTM decision paths in SQLite."""
import argparse
import json
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3

@dataclass(frozen=True)
class Case:
    id: str
    rule: str
    expected: dict
    changes: dict

MOBILE = {
    "SRC.SUBSCRIBER_PROFILE": [
        dict(MSISDN="910000000001", CIRCLE_CODE="M01", ACCOUNT_STATUS="ACTIVE",
             KYC_VERIFIED_FLAG="Y", CONNECTION_TYPE="PREPAID", ACTIVATION_DATE="2024-01-01")],
    "SRC.REGION_MASTER": [dict(CIRCLE_CODE="M01", REGION_TIER="TIER_1_METRO", CIRCLE_NAME=" Metro ")],
    "SRC.WEEKLY_USAGE_AGG": [dict(MSISDN="910000000001", WEEK_ID=202625, TOTAL_BYTES_7D=15032385536)],
    "SRC.PLAN_CATALOG_WEEKLY": [
        dict(TARGET_TIER="TIER_1_METRO", EFFECTIVE_WEEK=202625, IS_PROMO_ACTIVE=1,
             START_DT="2026-06-15", END_DT="2026-06-21", PLAN_ID="WK_UNLIM_5G_PRO",
             PRIORITY_RANK=1, BASE_DISC_PCT=10, MRP_PRICE=200)],
    "SRC.CHURN_RISK_SCORE": [dict(MSISDN="910000000001", SCORE_DATE="2026-06-16", RISK_SCORE=.75)],
    "SRC.DND_OPT_OUT": [dict(MSISDN="000000000000")],
}

REVENUE = {
    "RAW_SALES.ORDERS_HEADER": [
        dict(ORDER_ID="REV1", CUSTOMER_ID=101, ORDER_STATUS="COMPLETE", ORDER_DATE="2024-01-01",
             ORDER_TOTAL=1000, CURRENCY_CODE="USD", SOURCE_SYSTEM="WEB", DEVICE_TYPE="IOS", PROMO_CODE=None)],
    "RAW_SALES.ORDER_LINE_ITEMS": [
        dict(ORDER_ID="REV1", LINE_ITEM_ID=1, SKU_ID=501, IS_GIFT_CARD="N", QUANTITY=2,
             UNIT_PRICE=100, DISCOUNT_AMT=10, SHIP_DATE="2024-01-02", DELIVERY_DATE=None,
             UPDATED_AT="2024-01-03T12:00:00")],
    "CRM_DB.CUSTOMER_MASTER": [
        dict(CUST_ID=101, EFF_START_DT="2024-01-01", EFF_END_DT="2024-12-31",
             ACCOUNT_TYPE="RETAIL", LOYALTY_TIER="GOLD")],
    "MDM.PRODUCT_CATALOG": [
        dict(SKU_ID=501, IS_CURRENT_FLAG="Y", CATEGORY_CODE="GOODS", UNIT_COST=90, PROD_TYPE="PHYSICAL")],
    "FINANCE.DAILY_EXCHANGE_RATES": [
        dict(FROM_CURR="EUR", RATE_DATE="2024-01-01", TO_CURR="USD", RATE_TYPE="SPOT_CLOSE", EXCHANGE_RATE=1.1)],
    "RAW_SALES.RETURNS_AGG": [dict(ORIG_LINE_ITEM_ID=1, RETURN_STATUS="APPROVED", REFUND_AMT=0)],
}

S, R, U, P, C, D = MOBILE
O, I, H, G, F, T = REVENUE

def case(id, rule, expected, **changes):
    return Case(id, rule, expected, changes)

def change(id, rule, expected, table, fields):
    return Case(id, rule, expected, {table: fields})

MOBILE_CASES = [
    case("eligible", "Overview rows 4–11; Lookup R01", {"decision":"LOAD", "plan":"WK_UNLIM_5G_PRO", "discount":25, "charge":150}),
    change("inactive", "Overview row 8", {"decision":"ACCOUNT_STATUS"}, S, {"ACCOUNT_STATUS":"SUSPENDED"}),
    change("null_status", "Overview row 8", {"decision":"ACCOUNT_STATUS","status_ok":None}, S, {"ACCOUNT_STATUS":None}),
    change("kyc_failed", "Overview row 8", {"decision":"KYC"}, S, {"KYC_VERIFIED_FLAG":"N"}),
    change("postpaid", "Overview row 9", {"decision":"CONNECTION_TYPE"}, S, {"CONNECTION_TYPE":"POSTPAID"}),
    change("missing_region", "Overview row 4", {"decision":"REGION_JOIN"}, R, None),
    change("wrong_plan_week", "Overview row 6", {"decision":"PLAN_JOIN"}, P, {"EFFECTIVE_WEEK":202624}),
    change("inactive_plan", "Overview row 10", {"decision":"PLAN_ACTIVE"}, P, {"IS_PROMO_ACTIVE":0}),
    change("expired_plan", "Overview row 10", {"decision":"PLAN_DATE"}, P, {"END_DT":"2026-06-16"}),
    change("opted_out", "Overview row 11", {"decision":"DND_EXCLUSION"}, D, {"MSISDN":"910000000001"}),
    change("no_usage", "Overview row 5; Field Mapping row 6", {"decision":"PLAN_RULE_UNSPECIFIED","usage_matches":0,"gb":0}, U, None),
    change("stale_risk_score", "Overview row 7", {"decision":"PLAN_RULE_UNSPECIFIED","risk_matches":0}, C, {"SCORE_DATE":"2026-06-15"}),
    Case("winback_conflict", "Lookup R05 vs Field Mapping row 8", {"decision":"DISCOUNT_CONFLICT","plan":"WK_WINBACK_FREE_1GB","discount":25,"lookup_discount":100}, {
        U: None, C:{"RISK_SCORE":.8}, P:{"PLAN_ID":"WK_WINBACK_FREE_1GB"}}),
    Case("starter_day_89", "Field Mapping row 5; Lookup R02", {"decision":"LOAD","tenure":"NEW_USER","days":89,"plan":"WK_STARTER_DATA_PACK"}, {
        S:{"ACTIVATION_DATE":"2026-03-20"}, U:None, C:None, P:{"PLAN_ID":"WK_STARTER_DATA_PACK"}}),
    Case("urban_day_90", "Field Mapping row 5; Lookup R03", {"decision":"LOAD","tenure":"MID_TENURE","days":90,"plan":"WK_VALUE_COMBO_299","discount":15}, {
        S:{"ACTIVATION_DATE":"2026-03-19"}, R:{"REGION_TIER":"TIER_2_URBAN"}, U:{"TOTAL_BYTES_7D":7516192768},
        C:{"RISK_SCORE":.5}, P:{"TARGET_TIER":"TIER_2_URBAN","PLAN_ID":"WK_VALUE_COMBO_299"}}),
    Case("rural_no_usage", "Overview row 5; Lookup R04", {"decision":"LOAD","usage_matches":0,"gb":0,"plan":"WK_VOICE_SAVER_99","discount":10}, {
        R:{"REGION_TIER":"TIER_3_RURAL"}, U:None, C:None, P:{"TARGET_TIER":"TIER_3_RURAL","PLAN_ID":"WK_VOICE_SAVER_99"}}),
]

REVENUE_CASES = [
    case("eligible_usd", "MAP-03 to MAP-07, MAP-10", {"decision":"LOAD","strict_where":"FX_FILTER","gross":200,"net":190,"fx_matches":0}),
    change("cancelled", "ETL step 1", {"decision":"ORDER_STATUS"}, O, {"ORDER_STATUS":"CANCELLED"}),
    change("before_cutoff", "ETL step 1", {"decision":"ORDER_DATE"}, O, {"ORDER_DATE":"2023-12-31"}),
    change("no_order_item", "ETL step 2", {"decision":"ITEM_JOIN"}, I, None),
    change("gift_card", "ETL step 2", {"decision":"GIFT_CARD"}, I, {"IS_GIFT_CARD":"Y"}),
    change("zero_quantity", "ETL step 2", {"decision":"ITEM_QUANTITY"}, I, {"QUANTITY":0}),
    change("internal_staff", "ETL step 3; predicate placement unspecified", {"decision":"LOAD","strict_where":"CUSTOMER_FILTER","tier":"VIP_GUEST"}, H, {"ACCOUNT_TYPE":"INTERNAL_EMPLOYEE"}),
    change("customer_outside_scd", "ETL step 3; MAP-03", {"decision":"LOAD","strict_where":"CUSTOMER_FILTER","tier":"VIP_GUEST"}, H, {"EFF_START_DT":"2024-01-02"}),
    change("product_missing_category", "ETL step 4; predicate placement unspecified", {"decision":"PRODUCT_TYPE_UNRESOLVED","strict_where":"PRODUCT_FILTER"}, G, {"CATEGORY_CODE":None}),
    change("eligible_eur", "MAP-04, MAP-05", {"decision":"LOAD","strict_where":"LOAD","gross":220,"net":209,"fx_matches":1}, O, {"CURRENCY_CODE":"EUR"}),
    Case("missing_fx", "DQ-01; MAP-04 names a different error destination", {"decision":"QUARANTINE_DQ01","strict_where":"FX_FILTER"}, {O:{"CURRENCY_CODE":"EUR"}, F:None}),
    change("pending_return", "ETL step 6; MAP-05", {"decision":"LOAD","strict_where":"FX_FILTER","strict_branch_isolated":"RETURN_FILTER","net":190,"return_matches":0}, T, {"RETURN_STATUS":"PENDING","REFUND_AMT":50}),
    change("negative_revenue", "DQ-02", {"decision":"LOAD_WARN_DQ02","net":-60,"margin":0,"audit_flag":"NEG_REV_REVIEW"}, T, {"REFUND_AMT":250}),
    change("high_margin", "DQ-03", {"decision":"LOAD_INFO_DQ03","margin":100}, G, {"UNIT_COST":0}),
    change("physical_unshipped", "MAP-10", {"decision":"HOLD_UNSHIPPED"}, I, {"SHIP_DATE":None}),
    Case("digital_unshipped", "MAP-10", {"decision":"LOAD","recognition_date":"2024-01-01"}, {I:{"SHIP_DATE":None}, G:{"PROD_TYPE":"DIGITAL"}}),
    change("latest_duplicate", "DQ-04", {"decision":"LOAD","item_candidates":2,"item_winner_price":120,"gross":240}, I,
           [{"UNIT_PRICE":100},{"UNIT_PRICE":120,"UPDATED_AT":"2024-01-04T12:00:00"}]),
]

MOBILE_SQL = """
WITH profile AS (
 SELECT s.*, (SELECT COUNT(*) FROM SRC.REGION_MASTER r WHERE r.CIRCLE_CODE=s.CIRCLE_CODE) region_matches,
   (SELECT COUNT(*) FROM SRC.WEEKLY_USAGE_AGG u WHERE u.MSISDN=s.MSISDN AND u.WEEK_ID=202625) usage_matches,
   (SELECT COUNT(*) FROM SRC.CHURN_RISK_SCORE c WHERE c.MSISDN=s.MSISDN AND c.SCORE_DATE='2026-06-16') risk_matches,
   EXISTS(SELECT 1 FROM SRC.DND_OPT_OUT d WHERE d.MSISDN=s.MSISDN) opted_out,
   CAST(julianday('2026-06-17')-julianday(s.ACTIVATION_DATE) AS INTEGER) days
 FROM SRC.SUBSCRIBER_PROFILE s
), joined AS (
 SELECT s.*, r.REGION_TIER tier, p.PLAN_ID candidate, p.PRIORITY_RANK, p.IS_PROMO_ACTIVE=1 active_ok,
   '2026-06-17' BETWEEN p.START_DT AND p.END_DT date_ok, p.BASE_DISC_PCT, p.MRP_PRICE,
   (SELECT COUNT(*) FROM SRC.PLAN_CATALOG_WEEKLY pc WHERE pc.TARGET_TIER=r.REGION_TIER AND pc.EFFECTIVE_WEEK=202625) plan_matches,
   (p.IS_PROMO_ACTIVE=1 AND '2026-06-17' BETWEEN p.START_DT AND p.END_DT) valid_plan,
   p.END_DT || ' 23:59:59' offer_expiry_ts,
   upper(trim(r.CIRCLE_NAME)) region_name,
   CASE WHEN length(trim(s.MSISDN))=12 AND substr(trim(s.MSISDN),1,2)='91'
        THEN substr(trim(s.MSISDN),-10) ELSE trim(s.MSISDN) END subscriber_id,
   c.RISK_SCORE risk, ROUND(COALESCE(u.TOTAL_BYTES_7D,0)/1073741824.0/7,2) gb,
   CASE WHEN days<90 THEN 'NEW_USER' WHEN days BETWEEN 90 AND 365 THEN 'MID_TENURE'
        WHEN days>365 THEN 'LOYAL' ELSE 'NEW_USER' END tenure
 FROM profile s
 LEFT JOIN SRC.REGION_MASTER r ON r.CIRCLE_CODE=s.CIRCLE_CODE
 LEFT JOIN SRC.WEEKLY_USAGE_AGG u ON u.MSISDN=s.MSISDN AND u.WEEK_ID=202625
 LEFT JOIN SRC.PLAN_CATALOG_WEEKLY p ON p.TARGET_TIER=r.REGION_TIER AND p.EFFECTIVE_WEEK=202625
 LEFT JOIN SRC.CHURN_RISK_SCORE c ON c.MSISDN=s.MSISDN AND c.SCORE_DATE='2026-06-16'
), rules AS (
 SELECT *, ACCOUNT_STATUS='ACTIVE' status_ok, KYC_VERIFIED_FLAG='Y' kyc_ok,
   CONNECTION_TYPE IN ('PREPAID','HYBRID') segment_ok,
   CASE
    WHEN candidate='WK_UNLIM_5G_PRO' AND tier='TIER_1_METRO' AND tenure='LOYAL' AND gb>=2 AND risk>=.75 THEN 'R01'
    WHEN candidate='WK_STARTER_DATA_PACK' AND tier='TIER_1_METRO' AND tenure='NEW_USER' AND gb<1 THEN 'R02'
    WHEN candidate='WK_VALUE_COMBO_299' AND tier='TIER_2_URBAN' AND tenure='MID_TENURE' AND gb BETWEEN 1 AND 1.99 AND risk>=.50 THEN 'R03'
    WHEN candidate='WK_VOICE_SAVER_99' AND tier='TIER_3_RURAL' AND gb<.50 THEN 'R04'
    WHEN candidate='WK_WINBACK_FREE_1GB' AND gb=0 AND risk>=.80 THEN 'R05'
   END matched_rule,
   BASE_DISC_PCT + CASE WHEN risk>=.75 AND tenure='LOYAL' THEN 15 WHEN risk>=.50 THEN 5 ELSE 0 END discount
 FROM joined
), trace AS (
 SELECT *, CASE WHEN status_ok IS NOT TRUE THEN 'ACCOUNT_STATUS'
   WHEN kyc_ok IS NOT TRUE THEN 'KYC' WHEN segment_ok IS NOT TRUE THEN 'CONNECTION_TYPE'
   WHEN region_matches=0 THEN 'REGION_JOIN' WHEN plan_matches=0 THEN 'PLAN_JOIN'
   WHEN active_ok IS NOT TRUE THEN 'PLAN_ACTIVE' WHEN date_ok IS NOT TRUE THEN 'PLAN_DATE'
   WHEN opted_out THEN 'DND_EXCLUSION' WHEN matched_rule IS NULL THEN 'PLAN_RULE_UNSPECIFIED'
   WHEN matched_rule='R05' AND discount<>100 THEN 'DISCOUNT_CONFLICT'
   ELSE 'LOAD' END decision
 FROM rules
)
SELECT decision, status_ok, kyc_ok, segment_ok, region_matches, usage_matches, risk_matches,
       plan_matches, active_ok, date_ok, opted_out, candidate, matched_rule, gb, risk, days, tenure, discount,
       CASE WHEN matched_rule='R05' THEN 100 END lookup_discount,
       CASE WHEN decision IN ('LOAD','DISCOUNT_CONFLICT') THEN candidate END plan,
       ROUND(MRP_PRICE*(1-discount/100.0),2) charge,
       subscriber_id, region_name, offer_expiry_ts, PRIORITY_RANK
FROM trace
ORDER BY CASE WHEN decision IN ('LOAD','DISCOUNT_CONFLICT') THEN 0 ELSE 1 END, PRIORITY_RANK;
"""

REVENUE_SQL = """
WITH ranked_items AS (
 SELECT *, COUNT(*) OVER (PARTITION BY ORDER_ID,LINE_ITEM_ID) item_candidates,
 ROW_NUMBER() OVER (PARTITION BY ORDER_ID,LINE_ITEM_ID ORDER BY UPDATED_AT DESC) rn
 FROM RAW_SALES.ORDER_LINE_ITEMS
), joins AS (
 SELECT o.*, i.LINE_ITEM_ID, i.item_candidates, i.UNIT_PRICE, i.QUANTITY, i.IS_GIFT_CARD, i.DISCOUNT_AMT,
        i.DELIVERY_DATE, i.SHIP_DATE, g.PROD_TYPE, g.UNIT_COST, t.REFUND_AMT, h.LOYALTY_TIER,
        a.CUST_ID raw_customer_id, b.SKU_ID raw_product_id, x.FROM_CURR raw_fx_from, y.ORIG_LINE_ITEM_ID raw_return_id,
        h.CUST_ID matched_customer_id, g.SKU_ID matched_product_id,
        g.SKU_ID IS NOT NULL product_ok, h.CUST_ID IS NOT NULL customer_ok,
        f.FROM_CURR IS NOT NULL fx_matches, t.ORIG_LINE_ITEM_ID IS NOT NULL return_matches,
        f.EXCHANGE_RATE,
        CASE WHEN o.CURRENCY_CODE='USD' THEN 1.0 ELSE f.EXCHANGE_RATE END rate
 FROM RAW_SALES.ORDERS_HEADER o
 LEFT JOIN ranked_items i ON i.ORDER_ID=o.ORDER_ID AND i.rn=1
 LEFT JOIN CRM_DB.CUSTOMER_MASTER a ON o.CUSTOMER_ID=a.CUST_ID AND o.ORDER_DATE BETWEEN a.EFF_START_DT AND a.EFF_END_DT
 LEFT JOIN CRM_DB.CUSTOMER_MASTER h ON h.rowid=a.rowid AND h.ACCOUNT_TYPE<>'INTERNAL_EMPLOYEE'
 LEFT JOIN MDM.PRODUCT_CATALOG b ON i.SKU_ID=b.SKU_ID AND b.IS_CURRENT_FLAG='Y'
 LEFT JOIN MDM.PRODUCT_CATALOG g ON g.rowid=b.rowid AND g.CATEGORY_CODE IS NOT NULL
 LEFT JOIN FINANCE.DAILY_EXCHANGE_RATES x ON o.CURRENCY_CODE=x.FROM_CURR AND date(o.ORDER_DATE)=x.RATE_DATE AND x.TO_CURR='USD'
 LEFT JOIN FINANCE.DAILY_EXCHANGE_RATES f ON f.rowid=x.rowid AND f.RATE_TYPE='SPOT_CLOSE'
 LEFT JOIN RAW_SALES.RETURNS_AGG y ON i.LINE_ITEM_ID=y.ORIG_LINE_ITEM_ID
 LEFT JOIN RAW_SALES.RETURNS_AGG t ON t.rowid=y.rowid AND t.RETURN_STATUS='APPROVED'
), amounts AS (
 SELECT *, ORDER_STATUS NOT IN ('CANCELLED','TEST','FRAUD') status_ok, ORDER_DATE>='2024-01-01' date_ok,
        IS_GIFT_CARD='N' gift_ok, QUANTITY>0 quantity_ok,
        ROUND(UNIT_PRICE*QUANTITY*rate,4) gross,
        ROUND((UNIT_PRICE*QUANTITY-COALESCE(DISCOUNT_AMT,0)-COALESCE(REFUND_AMT,0))*rate,4) net,
        CASE WHEN LOYALTY_TIER IS NULL AND ORDER_TOTAL>=1000 THEN 'VIP_GUEST'
             ELSE COALESCE(LOYALTY_TIER,'STANDARD') END tier,
        CASE WHEN PROD_TYPE='DIGITAL' THEN date(ORDER_DATE)
             ELSE COALESCE(DELIVERY_DATE,date(SHIP_DATE,'+3 days')) END recognition_date
 FROM joins
), checks AS (
 SELECT *, CASE WHEN net<=0 THEN 0 ELSE ROUND((net-UNIT_COST*QUANTITY*rate)/net*100,2) END margin,
        CASE WHEN status_ok IS NOT TRUE THEN 'ORDER_STATUS' WHEN date_ok IS NOT TRUE THEN 'ORDER_DATE'
             WHEN LINE_ITEM_ID IS NULL THEN 'ITEM_JOIN' WHEN gift_ok IS NOT TRUE THEN 'GIFT_CARD'
             WHEN quantity_ok IS NOT TRUE THEN 'ITEM_QUANTITY' END base_drop
 FROM amounts
), trace AS (
 SELECT *, COALESCE(base_drop, CASE
   WHEN CURRENCY_CODE<>'USD' AND EXCHANGE_RATE IS NULL THEN 'QUARANTINE_DQ01'
   WHEN NOT product_ok THEN 'PRODUCT_TYPE_UNRESOLVED'
   WHEN recognition_date IS NULL THEN 'HOLD_UNSHIPPED' WHEN net<0 THEN 'LOAD_WARN_DQ02'
   WHEN margin<-50 OR margin>95 THEN 'LOAD_INFO_DQ03' ELSE 'LOAD' END) decision,
   CASE WHEN NOT customer_ok THEN 'CUSTOMER_FILTER' WHEN NOT product_ok THEN 'PRODUCT_FILTER'
        WHEN NOT fx_matches THEN 'FX_FILTER' WHEN NOT return_matches THEN 'RETURN_FILTER' END strict_join_drop
 FROM checks
)
SELECT decision, COALESCE(base_drop,strict_join_drop,decision) strict_where,
       CASE WHEN NOT return_matches THEN 'RETURN_FILTER' ELSE decision END strict_branch_isolated,
       status_ok,date_ok,gift_ok,quantity_ok,customer_ok,product_ok,fx_matches,return_matches,
       raw_customer_id IS NOT NULL customer_key_date_match, raw_product_id IS NOT NULL product_key_current_match,
       raw_fx_from IS NOT NULL fx_currency_date_match, raw_return_id IS NOT NULL raw_return_match,
       item_candidates,UNIT_PRICE item_winner_price,gross,net,margin,tier,recognition_date,
       CASE WHEN net<0 AND decision='LOAD_WARN_DQ02' THEN 'NEG_REV_REVIEW' END audit_flag
FROM trace;
"""

PROFILES = {
    "mobile": (MOBILE, MOBILE_CASES, MOBILE_SQL, "Mobile_STTM.xlsx"),
    "revenue": (REVENUE, REVENUE_CASES, REVENUE_SQL, "Mapping_2.xlsx"),
}

def quote(value):
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return str(value)

def fixture(template, changes):
    unknown = changes.keys() - template.keys()
    if unknown:
        raise ValueError(f"Unknown source tables: {sorted(unknown)}")
    rows = {}
    for table, baseline in template.items():
        patch = changes.get(table, {})
        variants = patch if isinstance(patch, list) else [] if patch is None else [patch]
        for variant in variants:
            if not isinstance(variant, dict) or variant.keys() - baseline[0].keys():
                raise ValueError(f"Invalid source columns for {table}: {variant}")
            if any(value is not None and type(value) not in (str, int, float) for value in variant.values()):
                raise ValueError(f"Source values for {table} must be scalar SQL literals")
        rows[table] = [baseline[0] | variant for variant in variants]
    return rows

def fixture_sql(template, rows):
    schemas = dict.fromkeys(table.split(".")[0] for table in template)
    ddl = [f"ATTACH DATABASE ':memory:' AS {name};" for name in schemas]
    dml = []
    for table, sample in template.items():
        fields = sample[0]
        types = {str:"TEXT", int:"INTEGER", float:"REAL", type(None):"TEXT"}
        columns = ", ".join(f"{name} {types[type(value)]}" for name, value in fields.items())
        ddl.append(f"CREATE TABLE {table} ({columns});")
        for row in rows[table]:
            values = ", ".join(quote(row[field]) for field in fields)
            dml.append(f"INSERT INTO {table} ({', '.join(fields)}) VALUES ({values});")
    return "\n".join(ddl), "\n".join(dml)

def execute(profile, scenario, folder):
    template, _, diagnostic, source = PROFILES[profile]
    rows = fixture(template, scenario.changes)
    setup, inserts = fixture_sql(template, rows)
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(setup + "\n" + inserts)
        trace = [dict(row) for row in conn.execute(diagnostic)]
    if len(trace) != 1:
        raise AssertionError(f"{scenario.id}: expected one diagnostic row, got {len(trace)}")
    failures = {k: {"expected": v, "actual": trace[0][k]}
                for k,v in scenario.expected.items() if trace[0][k] != v}
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "run_in_sqlite.sql").write_text(setup+"\n"+inserts+"\n"+diagnostic, encoding="utf-8")
    (folder / "inserts.sql").write_text(inserts+"\n", encoding="utf-8")
    report = dict(case=scenario.id, workbook=source, rule=scenario.rule, expected=scenario.expected,
                  trace=trace[0], verified=not failures, differences=failures, rows=rows)
    (folder / "report.json").write_text(json.dumps(report,indent=2)+"\n", encoding="utf-8")
    return report

def request_case(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    scenario = Case(**data)
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", scenario.id):
        raise ValueError("Custom case ID must start with a letter and use lowercase letters, digits, or underscores.")
    if not isinstance(scenario.expected, dict) or "decision" not in scenario.expected:
        raise ValueError("Custom cases must declare an expected decision.")
    if not isinstance(scenario.changes, dict):
        raise ValueError("Custom cases must declare source overrides as an object.")
    return scenario

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mapping", choices=["all", *PROFILES])
    parser.add_argument("--case", action="append", help="Case ID. Repeat to select multiple cases.")
    parser.add_argument("--request", type=Path, help="Run a structured custom case for one mapping.")
    parser.add_argument("--list", action="store_true", help="List documented cases for the selected mapping.")
    parser.add_argument("--output", type=Path, default=Path("sttm-results"))
    args = parser.parse_args()
    profiles = list(PROFILES) if args.mapping=="all" else [args.mapping]
    available = [(profile, case) for profile in profiles for case in PROFILES[profile][1]]
    if args.request:
        if args.mapping == "all" or args.case or args.list:
            parser.error("--request requires one mapping and cannot be combined with --case or --list.")
        available = [(args.mapping, request_case(args.request))]
    if args.case:
        missing = set(args.case) - {case.id for _,case in available}
        if missing:
            parser.error("Unknown case(s): " + ", ".join(sorted(missing)) + ". Use --list.")
        available = [(profile,case) for profile,case in available if case.id in args.case]
    if args.list:
        print(json.dumps([dict(mapping=p,id=c.id,rule=c.rule,expected=c.expected) for p,c in available],indent=2))
        return 0
    results = []
    for profile, scenario in available:
        result = execute(profile, scenario, args.output/profile/scenario.id)
        results.append({k: result[k] for k in ("case","workbook","expected","trace","verified","differences")})
        print(f"{profile}/{scenario.id}: {result['trace']['decision']} ({'PASS' if result['verified'] else 'FAIL'})")
    (args.output / "summary.json").write_text(json.dumps(results,indent=2)+"\n", encoding="utf-8")
    return int(any(not entry["verified"] for entry in results))

if __name__ == "__main__":
    raise SystemExit(main())