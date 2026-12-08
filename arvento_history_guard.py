#!/usr/bin/env python3
"""Independently reconcile every roster vehicle/day against Arvento Node history.

Only closed Istanbul days are eligible. Repairs are additive and reuse the
canonical GPS insert (including its recalculation queue and conflict handling).
An empty API response is explicitly unverified, never a zero-mileage success.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
import importlib.util
import json
import os
from pathlib import Path
import uuid
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb
import requests

from arvento_api_client import HEADERS, build_general_report_params, fetch_general_report_chunk
from parse_arvento_general_report import extract_xml, parse_general_report_rows
import sync_arvento_gps_to_postgres as canonical

TZ = ZoneInfo("Europe/Istanbul")
sync = canonical.implementation
LOCK_KEY = 719231408


@dataclass
class Check:
    day: date
    plate: str
    nodes: tuple[str, ...] = ()
    status: str = "UNCHECKED"
    source_points: int = 0
    missing_before: int = 0
    missing_after: int = 0
    inserted: int = 0
    local_points: int = 0
    cache_present: bool = False
    error: str = ""


def emit(kind: str, **values) -> None:
    print(json.dumps({"event": kind, **values}, ensure_ascii=False, default=str), flush=True)


def requested_days(end: date, count: int, today: date | None = None) -> list[date]:
    today = today or datetime.now(TZ).date()
    if not 1 <= count <= 31 or end >= today or (today-end).days+count > 60:
        raise ValueError("require 1–31 closed days within the last 60 days")
    return [end-timedelta(days=i) for i in reversed(range(count))]


def bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, TZ)
    return start, start+timedelta(days=1)


def valid_response(text: str) -> list:
    """Reject HTTP-200 faults and silently unparsed GPS records as well."""
    try:
        xml = extract_xml(text)
    except ValueError:
        if not text.lstrip().startswith("<NewDataSet"):
            raise
        xml = text.lstrip()
    tree = ET.fromstring(xml)
    names = [e.tag.rsplit("}", 1)[-1].lower() for e in tree.iter()]
    if any(n in {"error", "fault", "faultstring", "e"} for n in names):
        raise ValueError("Arvento returned an error/fault")
    if tree.tag.rsplit("}", 1)[-1].lower() not in {"dataset", "newdataset"}:
        raise ValueError("unexpected Arvento document")
    raw_count = names.count("general_x0020_report")
    records = [e for e in tree if list(e) and not e.tag.endswith("schema")]
    if not raw_count and not records:
        return []
    rows = parse_general_report_rows(text)
    if raw_count != len(rows):
        raise ValueError("Arvento GPS rows failed validation")
    # A table with a different name is not an empty GPS result.
    if not rows and records:
        raise ValueError("unrecognized nonempty Arvento report")
    return rows


def fetch_nodes(session) -> dict[str, set[str]]:
    params = {"Username": os.environ["ARVENTO_USER"],
              "PIN1": os.environ["ARVENTO_PIN1"],
              "PIN2": os.environ.get("ARVENTO_PIN2", ""), "Group": ""}
    response = session.post("https://ws.arvento.com/v1/report.asmx/GetNodesReturnObject",
                            data=params, timeout=60)
    response.raise_for_status()
    tree = ET.fromstring(response.content)
    result: dict[str, set[str]] = {}
    for e in tree.iter():
        fields = {c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in e}
        if "Error" in fields or "Fault" in fields:
            raise ValueError("node inventory unavailable")
        plate, node = sync.normalize_plate(fields.get("LicensePlate", "")), fields.get("Node", "")
        if plate and node:
            result.setdefault(plate, set()).add(node)
    if not result:
        raise ValueError("node inventory empty or unrecognized")
    return result


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS arvento_history_guard_runs (
            id TEXT PRIMARY KEY, started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at TIMESTAMPTZ, start_day DATE NOT NULL, end_day DATE NOT NULL,
            status TEXT NOT NULL, summary JSONB NOT NULL DEFAULT '{}'::jsonb)""")
        cur.execute("""CREATE TABLE IF NOT EXISTS arvento_history_checks (
            report_day DATE NOT NULL, normalized_plate TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES arvento_history_guard_runs(id),
            checked_at TIMESTAMPTZ NOT NULL DEFAULT now(), status TEXT NOT NULL,
            details JSONB NOT NULL, PRIMARY KEY(report_day, normalized_plate))""")
        cur.execute("""UPDATE arvento_history_guard_runs SET status='FAILED',finished_at=now(),
            summary='{"error":"interrupted_run"}'::jsonb
            WHERE status='RUNNING' AND started_at < now()-interval '2 hours'""")
    conn.commit()


def load_targets(conn, day: date, live_nodes: dict[str, set[str]]) -> list[Check]:
    start, end = bounds(day)
    with conn.cursor() as cur:
        cur.execute("""SELECT roster_day FROM consolidated_roster_snapshots
                       WHERE roster_day <= %s ORDER BY roster_day DESC LIMIT 1""", (day,))
        chosen = cur.fetchone()
        if not chosen:
            raise RuntimeError("no effective roster for closed day")
        cur.execute("""SELECT DISTINCT normalized_plate FROM consolidated_roster_entries
                       WHERE roster_day=%s AND normalized_plate<>'' ORDER BY normalized_plate""", chosen)
        plates = [p for (p,) in cur.fetchall()]
        if not plates:
            raise RuntimeError("effective roster has no vehicles")
        cur.execute("""SELECT normalized_plate,device_no FROM vehicle_distance_daily
                       WHERE report_day=%s AND COALESCE(device_no,'')<>''
                       UNION SELECT DISTINCT normalized_plate,device_no FROM gps_points
                       WHERE event_time >= %s AND event_time < %s AND device_no<>''""", (day,start,end))
        historical: dict[str, set[str]] = {}
        for p,n in cur.fetchall():
            historical.setdefault(p,set()).add(n)
        cur.execute("""SELECT DISTINCT ON(normalized_plate) normalized_plate,device_no
                       FROM vehicles WHERE COALESCE(device_no,'')<>'' AND
                       (first_seen_at IS NULL OR first_seen_at < %s)
                       ORDER BY normalized_plate,last_seen_at DESC NULLS LAST,device_no""", (end,))
        fallback = dict(cur.fetchall())
    conn.commit()  # Never hold a read transaction over network requests.
    return [Check(day,p,tuple(sorted(historical.get(p) or live_nodes.get(p) or
                                    ({fallback[p]} if p in fallback else set())))) for p in plates]


def local_state(conn, check: Check) -> tuple[set[str], bool]:
    start,end = bounds(check.day)
    with conn.cursor() as cur:
        cur.execute("""SELECT source_hash FROM gps_points WHERE normalized_plate=%s
                       AND event_time >= %s AND event_time < %s""", (check.plate,start,end))
        hashes = {r[0] for r in cur.fetchall()}
        cur.execute("""SELECT EXISTS(SELECT 1 FROM consolidated_report_cache
                       WHERE report_day=%s AND normalized_plate=%s)""", (check.day,check.plate))
        present = bool(cur.fetchone()[0])
    conn.commit()
    return hashes,present


def check_vehicle(conn, session, check: Check, repair: bool) -> Check:
    local,check.cache_present = local_state(conn,check)
    check.local_points = len(local)
    if not check.nodes:
        check.status = "NO_DEVICE"
        return check
    start,end = bounds(check.day)
    source = {}
    try:
        for node in check.nodes:
            params = build_general_report_params(os.environ["ARVENTO_USER"],
                os.environ["ARVENTO_PIN1"],os.environ.get("ARVENTO_PIN2",""),"",node,
                start.replace(tzinfo=None),end.replace(tzinfo=None),
                int(os.environ.get("ARVENTO_MINUTE_DIF","180")))
            response = fetch_general_report_chunk(session,params,60,2)
            parsed = valid_response(response.text)
            rows = sync.filter_rows_to_half_open_interval(parsed,start,end)
            if any(sync.normalize_plate(r.plate)!=check.plate or r.device_no!=node for r in rows):
                raise ValueError("node returned a different vehicle/device")
            source.update({sync.source_hash(r):r for r in rows})
        check.source_points = len(source)
        if not source:
            check.status = "SOURCE_EMPTY"
            return check
        missing = source.keys()-local
        check.missing_before = len(missing)
        if repair and missing:
            # Catalog probe avoids acquiring a parent partition DDL lock on normal runs.
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)",(f"gps_points_{check.day:%Y_%m_%d}",))
                exists = cur.fetchone()[0] is not None
            if not exists:
                canonical.ensure_partition(conn,check.day)
            conn.commit()
            sync.ensure_stage_table(conn)
            check.inserted,_ = sync.insert_rows(conn,[source[h] for h in missing],
                                                os.environ.get("ARVENTO_GROUP","TSM"))
            conn.commit()  # GPS and recalculation queue commit together.
        # Read again AFTER the repair commit; count equality alone is insufficient.
        after,check.cache_present = local_state(conn,check)
        check.local_points = len(after)
        check.missing_after = len(source.keys()-after)
        check.status = "MISSING" if check.missing_after else ("REPAIRED" if check.missing_before else "VERIFIED")
    except Exception as error:
        conn.rollback()
        check.status = "ERROR"
        # Do not persist HTTP payloads, credentials, or response bodies.
        check.error = type(error).__name__
    return check


def save_check(conn,run_id: str,check: Check) -> None:
    details = asdict(check)
    details["day"] = check.day.isoformat()
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO arvento_history_checks
            (report_day,normalized_plate,run_id,status,details)
            VALUES(%s,%s,%s,%s,%s) ON CONFLICT(report_day,normalized_plate)
            DO UPDATE SET run_id=EXCLUDED.run_id,checked_at=now(),
                status=EXCLUDED.status,details=EXCLUDED.details""",
            (check.day,check.plate,run_id,check.status,Jsonb(details)))
    conn.commit()


def result_status(checks: list[Check]) -> tuple[str,int]:
    if not checks or any(c.status in {"ERROR","MISSING","UNCHECKED"} or not c.cache_present for c in checks):
        return "FAILED",1
    if any(c.status in {"NO_DEVICE","SOURCE_EMPTY"} for c in checks):
        return "ATTENTION",2
    return "SUCCESS",0


def refresh_day(day: date, script: Path) -> None:
    spec = importlib.util.spec_from_file_location("arvento_guard_cache",script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.finalize(day,"history-guard-"+day.isoformat())


def run(days: list[date], repair: bool, cache_script: Path | None, plates: set[str]) -> int:
    run_id = str(uuid.uuid4())
    all_checks: list[Check] = []
    summary = {}
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn, requests.Session() as session:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)",(LOCK_KEY,))
            locked = cur.fetchone()[0]
        conn.commit()
        if not locked:
            raise RuntimeError("history guard is already running")
        if repair:
            ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO arvento_history_guard_runs(id,start_day,end_day,status)
                               VALUES(%s,%s,%s,'RUNNING')""",(run_id,days[0],days[-1]))
            conn.commit()
        try:
            session.headers.update(HEADERS)
            try:
                nodes = fetch_nodes(session)
            except Exception as error:
                nodes = {}
                emit("NODE_INVENTORY_UNAVAILABLE",error=type(error).__name__)
            for day in days:
                targets = load_targets(conn,day,nodes)
                if plates:
                    targets = [c for c in targets if c.plate in plates]
                    if {c.plate for c in targets} != plates:
                        raise ValueError("requested vehicle absent from effective roster")
                for check in targets:
                    check_vehicle(conn,session,check,repair)
                    all_checks.append(check)
                    if repair:save_check(conn,run_id,check)
                    emit("VEHICLE",**asdict(check))
                # Recalculate only changed/missing rows' day, under the pipeline cache lock.
                if repair and cache_script and any(c.inserted or not c.cache_present for c in targets):
                    refresh_day(day,cache_script)
                for check in targets:
                    _,check.cache_present = local_state(conn,check)
                    if repair:save_check(conn,run_id,check)
                emit("DAY",day=day,vehicles=len(targets),statuses=dict(Counter(c.status for c in targets)))
            status,code = result_status(all_checks)
            summary = {"status":status,"run_id":run_id,"vehicle_days":len(all_checks),
                       "statuses":dict(Counter(c.status for c in all_checks)),
                       "inserted":sum(c.inserted for c in all_checks),
                       "missing_after":sum(c.missing_after for c in all_checks),
                       "missing_cache":sum(not c.cache_present for c in all_checks)}
            emit("HISTORY_GUARD_RESULT",**summary)
        except Exception as error:
            conn.rollback()
            status,code = "FAILED",1
            summary = {"status":status,"error":type(error).__name__,"checked":len(all_checks)}
            emit("HISTORY_GUARD_RESULT",**summary)
        finally:
            if repair:
                with conn.cursor() as cur:
                    cur.execute("""UPDATE arvento_history_guard_runs SET finished_at=now(),status=%s,
                                   summary=%s WHERE id=%s""",(status,Jsonb(summary),run_id))
                conn.commit()
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end-date",type=date.fromisoformat,default=datetime.now(TZ).date()-timedelta(days=1))
    parser.add_argument("--days",type=int,default=3)
    parser.add_argument("--repair",action="store_true",help="persist checks and add missing GPS points")
    parser.add_argument("--cache-script",type=Path)
    parser.add_argument("--plate",action="append",default=[])
    args = parser.parse_args()
    if args.cache_script and not args.repair:parser.error("--cache-script requires --repair")
    return run(requested_days(args.end_date,args.days),args.repair,args.cache_script,
               {sync.normalize_plate(p) for p in args.plate})


if __name__ == "__main__":
    raise SystemExit(main())
