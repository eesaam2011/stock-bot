"""Add measured managed results without rewriting historical scorecard cells."""
import csv
from decimal import Decimal, InvalidOperation


RESULT_FIELD = "outcome_displayed_R"


def write_scorecard(source, destination, results):
    """Results are keyed by date, symbol and entry time, from corroborated events."""
    reader = csv.DictReader(source)
    fields = reader.fieldnames
    if fields:
        fields[0] = fields[0].removeprefix("\ufeff")
    identity_fields = ("date_riyadh", "symbol", "entry_time_riyadh")
    if not fields or any(field not in fields for field in (*identity_fields, "outcome_R")):
        raise ValueError("SCORECARD_SCHEMA")
    seen = set()
    rows = []
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError("SCORECARD_ROW_WIDTH")
        identity = tuple(row[field] for field in identity_fields)
        if identity in seen:
            raise ValueError("SCORECARD_IDENTITY_AMBIGUOUS")
        seen.add(identity)
        if identity in results:
            value = str(results[identity])
            if value != "UNKNOWN":
                try:
                    if not Decimal(value).is_finite():
                        raise ValueError("SCORECARD_RESULT")
                except InvalidOperation as exc:
                    raise ValueError("SCORECARD_RESULT") from exc
            row[RESULT_FIELD] = value
        else:
            row.setdefault(RESULT_FIELD, "UNKNOWN")
        rows.append(row)
    if results.keys() - seen:
        raise ValueError("SCORECARD_RESULT_WITHOUT_ROW")
    writer = csv.DictWriter(destination, fieldnames=(
        fields if RESULT_FIELD in fields else [*fields, RESULT_FIELD]))
    writer.writeheader()
    writer.writerows(rows)


def filtered_close_summary(events):
    """Summarize study events by opportunity without counting them as sent."""
    rows = {}
    for event in events:
        if event.get("stage") != "FILTERED_POSITION":
            continue
        identity = (event["symbol"], event["opid"], event["entry_time_utc"])
        row = rows.setdefault(identity, {
            "symbol": identity[0], "opid": identity[1], "entry_time_utc": identity[2],
            "classification": "مستبعد بالفلتر", "outcome_displayed_R": "UNKNOWN",
            "event_types": [],
        })
        kind = event["event_type"]
        if kind not in row["event_types"]:
            row["event_types"].append(kind)
        if kind in {"STOP", "POST_T1_EXIT", "FINAL"}:
            result = (event.get("transition") or {}).get("result_r")
            if result is not None:
                row["outcome_displayed_R"] = str(result)
    return list(rows.values())


def main():
    import argparse
    import json
    from datetime import datetime
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Export verified managed results and filtered studies for a close report.")
    parser.add_argument("source_card", type=Path)
    parser.add_argument("verified_results", type=Path, help="JSON list of verified results, with date_riyadh, symbol, entry_time_riyadh and outcome_displayed_R")
    parser.add_argument("events", type=Path, help="JSON list of decoded events")
    parser.add_argument("session", type=datetime.fromisoformat, help="Session date in Riyadh")
    parser.add_argument("output_directory", type=Path)
    args = parser.parse_args()
    results = {}
    session_date = args.session.date().isoformat()
    for row in json.loads(args.verified_results.read_text()):
        key = (row["date_riyadh"], row["symbol"], row["entry_time_riyadh"])
        if key in results or key[0] != session_date:
            raise ValueError("VERIFIED_RESULT_SESSION_OR_IDENTITY")
        results[key] = row[RESULT_FIELD]
    from zoneinfo import ZoneInfo
    riyadh = ZoneInfo("Asia/Riyadh")
    events = (row.get("event", row) for row in json.loads(args.events.read_text()))
    studies = filtered_close_summary(
        row for row in events if row.get("stage") == "FILTERED_POSITION"
        and datetime.fromisoformat(row["entry_time_utc"]).astimezone(riyadh).date() == args.session.date()
    )
    args.output_directory.mkdir(parents=True, exist_ok=True)
    from io import StringIO
    output = StringIO(newline="")
    with args.source_card.open(encoding="utf-8-sig", newline="") as source:
        write_scorecard(source, output, results)
    (args.output_directory / "IPR_alert_scorecard.csv").write_bytes(output.getvalue().encode())
    (args.output_directory / "filtered_close_summary.json").write_text(
        json.dumps(studies, ensure_ascii=False, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
