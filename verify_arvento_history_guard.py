#!/usr/bin/env python3
"""Offline regressions for false completeness and additive GPS recovery."""
from datetime import date, datetime, timedelta
import os
import unittest
from unittest.mock import MagicMock, patch

import arvento_history_guard as guard
from parse_arvento_general_report import ApiRow

DAY = date(2026,12,7)


def point(hour=12, plate="34 HTN 793", node="K1200130753"):
    return ApiRow(plate,datetime(2026,12,7,hour),36.1,33.1,20.0,1.0,"","",node,
                  "","","","","")


class HistoryGuardTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ,{"ARVENTO_USER":"test","ARVENTO_PIN1":"pin-for-test",
                                         "ARVENTO_PIN2":"two","ARVENTO_GROUP":"TSM"})
        self.env.start();self.addCleanup(self.env.stop)

    def exercise(self, points, before, after=None, repair=True):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.fetchone.return_value=("existing_partition",)
        check = guard.Check(DAY,"34HTN793",("K1200130753",))
        states=[(set(before),True),(set(before if after is None else after),True)]
        with patch.object(guard,"local_state",side_effect=states), \
             patch.object(guard,"fetch_general_report_chunk") as fetch, \
             patch.object(guard,"valid_response",return_value=points), \
             patch.object(guard.sync,"insert_rows",return_value=(1,{("34HTN793",DAY)})) as insert, \
             patch.object(guard.sync,"ensure_stage_table"), \
             patch.object(guard.canonical,"ensure_partition") as partition:
            guard.check_vehicle(conn,MagicMock(),check,repair)
            calls=insert.call_args_list
            partition.assert_not_called()
            params=fetch.call_args.args[1]
        return check,calls,params,conn

    def test_partial_history_with_equal_point_counts_is_repaired_by_hash(self):
        a,b=point(10),point(12)
        ha,hb=guard.sync.source_hash(a),guard.sync.source_hash(b)
        result,calls,params,conn=self.exercise([a,b],{ha,"unrelated"},{ha,hb,"unrelated"})
        self.assertEqual(result.status,"REPAIRED")
        self.assertEqual((result.source_points,result.missing_before,result.missing_after),(2,1,0))
        self.assertEqual(calls[0].args[1],[b])
        self.assertEqual(params["Group"],"")
        self.assertEqual(params["Node"],"K1200130753")
        self.assertGreaterEqual(conn.commit.call_count,2)

    def test_repeated_verification_does_not_insert_duplicates(self):
        a=point();h=guard.sync.source_hash(a)
        result,calls,_,_=self.exercise([a,a],{h})
        self.assertEqual(result.status,"VERIFIED")
        self.assertEqual(result.source_points,1)
        self.assertEqual(calls,[])

    def test_unsaved_points_are_not_reported_as_repaired(self):
        result,_,_,_=self.exercise([point()],set(),set())
        self.assertEqual(result.status,"MISSING")
        self.assertEqual(result.missing_after,1)
        self.assertEqual(guard.result_status([result]),("FAILED",1))

    def test_empty_source_preserves_existing_history_and_requires_attention(self):
        result,calls,_,_=self.exercise([],{"saved"})
        self.assertEqual(result.status,"SOURCE_EMPTY")
        self.assertEqual(result.local_points,1)
        self.assertFalse(calls)
        self.assertEqual(guard.result_status([result]),("ATTENTION",2))

    def test_wrong_plate_is_not_inserted(self):
        result,calls,_,conn=self.exercise([point(plate="06 EES 907")],set())
        self.assertEqual(result.status,"ERROR")
        self.assertFalse(calls)
        self.assertEqual(result.error,"ValueError")
        self.assertNotIn("pin",result.error)
        conn.rollback.assert_called_once()

    def test_wrong_device_is_not_inserted(self):
        result,calls,_,_=self.exercise([point(node="other")],set())
        self.assertEqual(result.status,"ERROR")
        self.assertFalse(calls)

    def test_end_boundary_is_excluded_and_missing_points_are_read_only(self):
        end=point();end=ApiRow(**{**end.__dict__,"timestamp":datetime(2026,12,8)})
        result,calls,_,_=self.exercise([point(),end],set(),repair=False)
        self.assertEqual(result.source_points,1)
        self.assertEqual(result.status,"MISSING")
        self.assertFalse(calls)

    def test_no_device_never_calls_group_api(self):
        with patch.object(guard,"local_state",return_value=(set(),True)), \
             patch.object(guard,"fetch_general_report_chunk") as fetch:
            c=guard.check_vehicle(MagicMock(),MagicMock(),guard.Check(DAY,"UNKNOWN"),True)
        self.assertEqual(c.status,"NO_DEVICE");fetch.assert_not_called()
        self.assertEqual(guard.result_status([c]),("ATTENTION",2))

    def test_missing_cache_prevents_success_even_with_all_gps(self):
        self.assertEqual(guard.result_status([guard.Check(DAY,"A",status="VERIFIED")]),("FAILED",1))

    def test_closed_day_window_and_istanbul_boundaries(self):
        self.assertEqual(guard.requested_days(DAY,3,date(2026,12,8)),
                         [date(2026,12,5),date(2026,12,6),DAY])
        for end,count in [(date(2026,12,8),1),(DAY,0),(DAY,32),(date(2026,9,1),3)]:
            with self.assertRaises(ValueError):guard.requested_days(end,count,date(2026,12,8))
        start,end=guard.bounds(DAY)
        self.assertEqual(start.utcoffset(),timedelta(hours=3))
        self.assertEqual(end-start,timedelta(days=1))

    def test_fault_html_and_malformed_rows_are_not_empty_success(self):
        for xml in ["<html>login</html>","<DataSet><Error>denied</Error></DataSet>",
                    "<DataSet><General_x0020_Report><License_x0020_Plate>A</License_x0020_Plate></General_x0020_Report></DataSet>",
                    "<DataSet><DifferentTable><Value>1</Value></DifferentTable></DataSet>"]:
            with self.assertRaises((ValueError,guard.ET.ParseError)):guard.valid_response(xml)
        self.assertEqual(guard.valid_response('<NewDataSet />'),[])

    def test_node_inventory_is_not_limited_to_the_tsm_group(self):
        session=MagicMock();session.post.return_value.content=b'<DataSet><NodeInfo><Node>K1</Node><LicensePlate>34 HTN 793</LicensePlate></NodeInfo></DataSet>'
        self.assertEqual(guard.fetch_nodes(session),{"34HTN793":{"K1"}})
        self.assertEqual(session.post.call_args.kwargs['data']['Group'],"")

    def test_historical_device_is_used_even_when_absent_from_current_nodes(self):
        conn=MagicMock();cur=conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value=(DAY,)
        cur.fetchall.side_effect=[[('34HTN793',)],[('34HTN793','old-node')],[('34HTN793','new-node')]]
        checks=guard.load_targets(conn,DAY,{'34HTN793':{'live-node'}})
        self.assertEqual(checks[0].nodes,('old-node',))
        conn.commit.assert_called_once()


if __name__ == '__main__':unittest.main()
