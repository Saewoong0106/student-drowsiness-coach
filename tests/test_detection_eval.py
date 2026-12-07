"""Unit and CLI integration tests for quantitative detection evaluation (Issue #11 / T11)."""

import json
from pathlib import Path
import tempfile
import unittest

from scripts import evaluate_detection
from study_coach.contracts import Event
from study_coach.detection_eval import (
    GroundTruthEvent,
    VideoManifestItem,
    aggregate_detection_evaluations,
    evaluate_session_detection,
    format_detection_report_markdown,
    load_ground_truth_annotations,
    load_saved_predictions,
    match_events_one_to_one,
    temporal_iou,
    validate_subject_split_disjoint,
)
from study_coach.session import StudySession
from study_coach.storage import SessionStore


class DetectionEvalTests(unittest.TestCase):
    def test_temporal_iou_basic_and_disjoint(self):
        self.assertAlmostEqual(temporal_iou(10.0, 14.0, 10.0, 14.0), 1.0)
        self.assertAlmostEqual(temporal_iou(10.0, 14.0, 12.0, 16.0), 2.0 / 6.0)
        self.assertEqual(temporal_iou(10.0, 12.0, 12.0, 15.0), 0.0)
        self.assertEqual(temporal_iou(10.0, 10.0, 10.0, 12.0), 0.0)

    def test_one_to_one_matching_penalizes_duplicates_as_fp(self):
        gts = [
            GroundTruthEvent("vid-1", "eye_closure_suspected", 20.0, 26.0, reviewed=True),
        ]
        preds = [
            Event("ev-1", "sess-1", "eye_closure_suspected", 20.0, 22.0, 25.5),
            # Duplicate overlapping prediction on the same GT must be counted as FP
            Event("ev-2", "sess-1", "eye_closure_suspected", 20.5, 22.5, 26.0),
        ]
        res = match_events_one_to_one(gts, preds, iou_threshold=0.5)
        self.assertEqual(res["tp"], 1)
        self.assertEqual(res["fp"], 1)
        self.assertEqual(res["fn"], 0)
        self.assertAlmostEqual(res["precision"], 0.5)
        self.assertAlmostEqual(res["recall"], 1.0)
        self.assertAlmostEqual(res["f1"], 2.0 / 3.0)
        self.assertFalse(res["target_met"])

    def test_one_to_one_matching_handles_exact_half_boundary_via_augmenting_path(self):
        # G1=[0,4], G2=[2,4]; P1=[0,2], P2=[2,4].
        # IoU(G1,P1)=0.5, IoU(G1,P2)=0.5, IoU(G2,P2)=1.0 -> optimal matching pairs (G1,P1) and (G2,P2) -> TP=2
        gts = [
            GroundTruthEvent("vid-b", "head_down", 0.0, 4.0, reviewed=True),
            GroundTruthEvent("vid-b", "head_down", 2.0, 4.0, reviewed=True),
        ]
        preds = [
            Event("p1", "s1", "head_down", 0.0, 3.0, 2.0),
            Event("p2", "s1", "head_down", 2.0, 4.0, 4.0),
        ]
        res = match_events_one_to_one(gts, preds, iou_threshold=0.5)
        self.assertEqual(res["tp"], 2)
        self.assertEqual(res["fp"], 0)
        self.assertEqual(res["fn"], 0)
        self.assertAlmostEqual(res["f1"], 1.0)

    def test_session_evaluation_computes_false_alarms_per_hour_and_latency(self):
        snapshot = {
            "session_id": "sess-eval-1",
            "setup_seconds": 10.0,
            "study_seconds": 1800.0,
            "break_seconds": 0.0,
            "observable_seconds": 1800.0,
            "unobservable_seconds": 0.0,
            "pose_observable_seconds": 1800.0,
            "baseline": 0.28,
        }
        gts = [
            GroundTruthEvent("vid-eval-1", "eye_closure_suspected", 100.0, 104.0, reviewed=True),
            GroundTruthEvent("vid-eval-1", "head_down", 300.0, 306.0, reviewed=True),
        ]
        preds = [
            # True positive eye closure: started 100.0, threshold met at 102.0, confirmed at 102.05
            Event("e-tp", "sess-eval-1", "eye_closure_suspected", 100.0, 102.05, 104.0),
            # False positive eye closure during normal interval
            Event("e-fp", "sess-eval-1", "eye_closure_suspected", 500.0, 502.10, 504.5),
            # True positive head down: started 300.0, threshold met at 303.0, confirmed at 303.08
            Event("h-tp", "sess-eval-1", "head_down", 300.0, 303.08, 306.0),
        ]
        report = evaluate_session_detection(
            snapshot,
            preds,
            gts,
            video_id="vid-eval-1",
            frame_count=27000,
            wall_elapsed_s=1200.0,
            event_wall_latencies_s={"e-tp": 0.02, "e-fp": 0.03, "h-tp": 0.02},
        )
        self.assertTrue(report["calibration_succeeded"])
        self.assertAlmostEqual(report["mean_fps"], 22.5)
        self.assertTrue(report["fps_target_met"])
        self.assertTrue(report["latency_target_met"])

        eye_m = report["event_metrics"]["eye_closure_suspected"]
        self.assertEqual(eye_m["tp"], 1)
        self.assertEqual(eye_m["fp"], 1)
        self.assertTrue(eye_m["small_normal_sample_warning"])
        # Normal observable seconds = 1800 - 4 = 1796s (~0.4989h) -> 1 FP / 0.4989h > 2.0/h
        self.assertGreater(eye_m["false_alarms_per_hour"], 2.0)
        self.assertFalse(eye_m["false_alarm_target_met"])

        head_m = report["event_metrics"]["head_down"]
        self.assertAlmostEqual(head_m["f1"], 1.0)
        self.assertEqual(head_m["false_alarms_per_hour"], 0.0)
        self.assertTrue(head_m["false_alarm_target_met"])

    def test_subject_split_disjoint_detects_subject_and_path_leakage(self):
        clean_items = [
            VideoManifestItem("UTA-RLDD", "subj-01", "s1", "videos/01_a.mp4", split="dev"),
            VideoManifestItem("UTA-RLDD", "subj-02", "s2", "videos/02_a.mp4", split="test"),
        ]
        self.assertEqual(validate_subject_split_disjoint(clean_items), [])

        leaked_items = clean_items + [
            VideoManifestItem("UTA-RLDD", "subj-01", "s3", "videos/01_b.mp4", split="test"),
        ]
        errors = validate_subject_split_disjoint(leaked_items)
        self.assertEqual(len(errors), 1)
        self.assertIn("subject_split_leakage:UTA-RLDD:subj-01", errors[0])

    def test_csv_annotations_sqlite_predictions_and_cli_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # 1. Create a real SQLite session via StudySession + SessionStore
            db_path = tmp_path / "eval_sessions.sqlite3"
            session = StudySession(source="video", goal="clip-alpha")
            for idx in range(0, 350):
                t = idx * 0.1
                ear = 0.14 if 15.0 <= t < 18.0 else 0.30
                pitch = 24.0 if 22.0 <= t < 26.0 else 1.0
                session.step(t, ear, pitch, eye_valid=True, pose_valid=True)
            session.finish(35.0, "video_end")
            store = SessionStore(db_path)
            export_dir = tmp_path / "exported"
            try:
                store.save(session)
                store.export(session.session_id, export_dir)
            finally:
                store.close()

            # 2. Write matching CSV ground-truth file
            csv_path = tmp_path / "annotations.csv"
            csv_path.write_text(
                "video_id,event_type,start_s,end_s,annotator,reviewed\n"
                "clip-alpha,eye_closure_suspected,15.0,18.0,suyeongim320,true\n"
                "clip-alpha,head_down,22.0,26.0,suyeongim320,true\n",
                encoding="utf-8",
            )
            gts = load_ground_truth_annotations(csv_path)
            self.assertEqual(len(gts), 2)
            loaded_preds = load_saved_predictions(db_path)
            self.assertEqual(len(loaded_preds), 1)
            exported_preds = load_saved_predictions(export_dir)
            self.assertEqual(len(exported_preds), 1)

            # 3. Run CLI with --predictions + --annotations
            out_dir = tmp_path / "out_db"
            rc = evaluate_detection.main(
                [
                    "--predictions",
                    str(db_path),
                    "--annotations",
                    str(csv_path),
                    "--output-dir",
                    str(out_dir),
                ]
            )
            self.assertEqual(rc, 0)
            summary = json.loads((out_dir / "detection_evaluation_summary.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(summary["event_metrics"]["eye_closure_suspected"]["f1"], 1.0)
            self.assertAlmostEqual(summary["event_metrics"]["head_down"]["f1"], 1.0)
            md = format_detection_report_markdown(summary)
            self.assertIn("1.000", md)

            # 4. Run CLI --synthetic-demo mode
            syn_dir = tmp_path / "out_syn"
            rc_syn = evaluate_detection.main(["--synthetic-demo", "--output-dir", str(syn_dir)])
            self.assertEqual(rc_syn, 0)
            syn_summary = json.loads(
                (syn_dir / "detection_evaluation_summary.json").read_text(encoding="utf-8")
            )
            self.assertTrue(syn_summary["is_synthetic_pipeline_check"])
            self.assertAlmostEqual(syn_summary["event_metrics"]["eye_closure_suspected"]["f1"], 1.0)
            self.assertAlmostEqual(syn_summary["event_metrics"]["head_down"]["f1"], 1.0)


if __name__ == "__main__":
    unittest.main()
