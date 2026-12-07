"""Quantitative detection evaluation for eye-closure and head-down events (Issue #11 / T11)."""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import time
from typing import Iterable

from .contracts import (
    Event,
    merge_intervals,
    merged_interval_seconds,
)
from .session import Settings, StudySession

EVALUATED_EVENT_TYPES = ("eye_closure_suspected", "head_down")
ANNOTATION_TYPE_ALIASES = {
    "eye_closure": "eye_closure_suspected",
    "eye_closure_suspected": "eye_closure_suspected",
    "drowsiness": "eye_closure_suspected",
    "head_down": "head_down",
    "unobservable": "unobservable",
    "normal": "normal",
    "writing": "writing",
}

TARGET_EVENT_F1 = 0.85
TARGET_MAX_FALSE_ALARMS_PER_HOUR = 2.0
TARGET_MIN_MEAN_FPS = 10.0
TARGET_MAX_P95_ALARM_LATENCY_S = 1.0
RECOMMENDED_NORMAL_OBSERVABLE_SECONDS = 3600.0


def _parse_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "t")
    return False


def _percentile_95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


def normalize_annotation_event_type(raw_type: str) -> str:
    key = (raw_type or "").strip().lower()
    if key not in ANNOTATION_TYPE_ALIASES:
        raise ValueError(f"Unsupported annotation event_type: {raw_type!r}")
    return ANNOTATION_TYPE_ALIASES[key]


@dataclass(frozen=True)
class GroundTruthEvent:
    """Human-labeled ground-truth time interval defined in docs/datasets.md."""

    video_id: str
    event_type: str
    start_s: float
    end_s: float
    annotator: str = "human"
    reviewed: bool = False
    notes: str = ""

    def __post_init__(self):
        vid = (self.video_id or "").strip()
        if not vid:
            raise ValueError("video_id must be a non-empty string")
        norm_type = normalize_annotation_event_type(self.event_type)
        start_val = float(self.start_s)
        end_val = float(self.end_s)
        if not (math.isfinite(start_val) and math.isfinite(end_val)):
            raise ValueError("GroundTruthEvent start_s and end_s must be finite numbers")
        if start_val < 0.0 or end_val <= start_val:
            raise ValueError("GroundTruthEvent must satisfy 0 <= start_s < end_s")
        object.__setattr__(self, "video_id", vid)
        object.__setattr__(self, "event_type", norm_type)
        object.__setattr__(self, "start_s", start_val)
        object.__setattr__(self, "end_s", end_val)
        object.__setattr__(self, "annotator", (self.annotator or "human").strip() or "human")
        object.__setattr__(self, "reviewed", _parse_bool(self.reviewed))
        object.__setattr__(self, "notes", str(self.notes or ""))

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "GroundTruthEvent":
        return cls(
            video_id=str(data.get("video_id") or data.get("session_id") or ""),
            event_type=str(data["event_type"]),
            start_s=float(data["start_s"]),
            end_s=float(data["end_s"]),
            annotator=str(data.get("annotator", "human")),
            reviewed=_parse_bool(data.get("reviewed", False)),
            notes=str(data.get("notes", "")),
        )


@dataclass(frozen=True)
class VideoManifestItem:
    """Evaluation video metadata item defined in docs/datasets.md."""

    dataset: str
    subject_id: str
    session_id: str
    path: str
    split: str = "test"
    source_url: str = ""
    terms_checked: bool = False
    calibration_available: bool = True
    video_id: str = ""
    calibration_video_path: str = ""
    calibration_start_s: float | None = None

    def __post_init__(self):
        for field_name in ("dataset", "subject_id", "session_id", "path", "split"):
            val = str(getattr(self, field_name) or "").strip()
            if not val:
                raise ValueError(f"VideoManifestItem.{field_name} must be non-empty")
            object.__setattr__(self, field_name, val)
        vid = (self.video_id or "").strip() or self.session_id
        object.__setattr__(self, "video_id", vid)
        object.__setattr__(self, "terms_checked", _parse_bool(self.terms_checked))
        object.__setattr__(self, "calibration_available", _parse_bool(self.calibration_available))
        if self.calibration_start_s is not None and str(self.calibration_start_s).strip() != "":
            c_start = float(self.calibration_start_s)
            if not math.isfinite(c_start) or c_start < 0.0:
                raise ValueError("calibration_start_s must be a non-negative finite number")
            object.__setattr__(self, "calibration_start_s", c_start)
        else:
            object.__setattr__(self, "calibration_start_s", None)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "VideoManifestItem":
        raw_cal_start = data.get("calibration_start_s")
        cal_start = None if raw_cal_start in (None, "") else float(raw_cal_start)
        return cls(
            dataset=str(data["dataset"]),
            subject_id=str(data["subject_id"]),
            session_id=str(data["session_id"]),
            path=str(data["path"]),
            split=str(data.get("split", "test")),
            source_url=str(data.get("source_url", "")),
            terms_checked=_parse_bool(data.get("terms_checked", False)),
            calibration_available=_parse_bool(data.get("calibration_available", True)),
            video_id=str(data.get("video_id") or data["session_id"]),
            calibration_video_path=str(data.get("calibration_video_path", "")),
            calibration_start_s=cal_start,
        )


def load_ground_truth_annotations(path: str | Path) -> list[GroundTruthEvent]:
    """Load GroundTruthEvent list from CSV, JSONL, or JSON."""
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    raw_rows: list[dict] = []
    text = file_path.read_text(encoding="utf-8-sig")
    if suffix == ".csv":
        reader = csv.DictReader(line for line in text.splitlines() if line.strip())
        raw_rows = list(reader)
    elif suffix == ".jsonl":
        raw_rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        payload = json.loads(text)
        if isinstance(payload, dict):
            raw_rows = list(payload.get("annotations") or payload.get("events") or [])
        elif isinstance(payload, list):
            raw_rows = payload
        else:
            raise ValueError(f"Unsupported JSON annotation structure in {file_path}")
    return [GroundTruthEvent.from_dict(row) for row in raw_rows]


def load_video_manifest(path: str | Path) -> list[VideoManifestItem]:
    """Load VideoManifestItem list from CSV, JSONL, or JSON."""
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    text = file_path.read_text(encoding="utf-8-sig")
    if suffix == ".csv":
        rows = list(csv.DictReader(line for line in text.splitlines() if line.strip()))
    elif suffix == ".jsonl":
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        payload = json.loads(text)
        rows = list(payload.get("videos", payload)) if isinstance(payload, dict) else list(payload)
    return [VideoManifestItem.from_dict(row) for row in rows]


def validate_subject_split_disjoint(items: Iterable[VideoManifestItem | dict]) -> list[str]:
    """Ensure the same subject_id or source video path never appears across multiple splits."""
    typed = [it if isinstance(it, VideoManifestItem) else VideoManifestItem.from_dict(it) for it in items]
    subject_splits: dict[tuple[str, str], set[str]] = {}
    path_splits: dict[str, set[str]] = {}
    for item in typed:
        subject_key = (item.dataset, item.subject_id)
        subject_splits.setdefault(subject_key, set()).add(item.split)
        norm_path = str(Path(item.path))
        path_splits.setdefault(norm_path, set()).add(item.split)

    errors: list[str] = []
    for (dataset, subject_id), splits in sorted(subject_splits.items()):
        if len(splits) > 1:
            errors.append(f"subject_split_leakage:{dataset}:{subject_id}:{','.join(sorted(splits))}")
    for norm_path, splits in sorted(path_splits.items()):
        if len(splits) > 1:
            errors.append(f"video_path_split_leakage:{norm_path}:{','.join(sorted(splits))}")
    return errors


def temporal_iou(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    """Compute 1D temporal Intersection-over-Union for [a_start, a_end] and [b_start, b_end]."""
    a0, a1 = float(a_start), float(a_end)
    b0, b1 = float(b_start), float(b_end)
    if a1 <= a0 or b1 <= b0:
        return 0.0
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    if inter <= 0.0:
        return 0.0
    union = (a1 - a0) + (b1 - b0) - inter
    return inter / union if union > 0.0 else 0.0


def _coerce_predicted_event(raw: Event | dict) -> Event:
    if isinstance(raw, Event):
        return raw
    return Event.from_dict(raw)


def _predicted_interval(event: Event, session_end_s: float | None = None) -> tuple[float, float]:
    start_s = float(event.condition_started_s)
    if event.ended_s is not None:
        end_s = float(event.ended_s)
    elif session_end_s is not None and float(session_end_s) >= event.confirmed_s:
        end_s = float(session_end_s)
    else:
        end_s = float(event.confirmed_s)
    return start_s, max(start_s, end_s)


def match_events_one_to_one(
    gt_events: Iterable[GroundTruthEvent],
    pred_events: Iterable[Event | dict],
    *,
    session_end_s: float | None = None,
    iou_threshold: float = 0.5,
) -> dict:
    """One-to-one matching between GT and predicted events with IoU >= threshold; duplicates count as FP."""
    if not (0.0 < float(iou_threshold) <= 1.0):
        raise ValueError("iou_threshold must be in (0, 1]")

    gts = sorted(list(gt_events), key=lambda g: (g.start_s, g.end_s))
    preds = sorted(
        [_coerce_predicted_event(p) for p in pred_events],
        key=lambda e: (e.condition_started_s, e.confirmed_s),
    )
    pred_spans = [_predicted_interval(e, session_end_s=session_end_s) for e in preds]

    # Build adjacency list per GT sorted by descending IoU (tie-breaker: closer start_s)
    adj: list[list[tuple[int, float]]] = []
    for gt in gts:
        candidates: list[tuple[int, float]] = []
        for p_idx, (p_start, p_end) in enumerate(pred_spans):
            score = temporal_iou(gt.start_s, gt.end_s, p_start, p_end)
            if score + 1e-12 >= iou_threshold:
                candidates.append((p_idx, score))
        candidates.sort(key=lambda item: (-item[1], abs(gt.start_s - pred_spans[item[0]][0]), item[0]))
        adj.append(candidates)

    # Augmenting-path bipartite matching (maximizes matched cardinality while prioritizing higher IoU)
    pred_to_gt: dict[int, int] = {}

    def _try_augment(g_idx: int, visited_preds: set[int]) -> bool:
        for p_idx, _score in adj[g_idx]:
            if p_idx in visited_preds:
                continue
            visited_preds.add(p_idx)
            prev_g = pred_to_gt.get(p_idx)
            if prev_g is None or _try_augment(prev_g, visited_preds):
                pred_to_gt[p_idx] = g_idx
                return True
        return False

    # Process GTs with highest best-IoU first so greedy choices align with maximum IoU
    gt_order = sorted(
        range(len(gts)),
        key=lambda idx: (-(adj[idx][0][1] if adj[idx] else -1.0), gts[idx].start_s, idx),
    )
    for g_idx in gt_order:
        _try_augment(g_idx, set())

    matched_pairs = []
    matched_gt_indices: set[int] = set()
    matched_pred_indices: set[int] = set()
    for p_idx, g_idx in sorted(pred_to_gt.items(), key=lambda kv: (gts[kv[1]].start_s, kv[0])):
        gt = gts[g_idx]
        pred = preds[p_idx]
        p_start, p_end = pred_spans[p_idx]
        iou_val = temporal_iou(gt.start_s, gt.end_s, p_start, p_end)
        matched_gt_indices.add(g_idx)
        matched_pred_indices.add(p_idx)
        matched_pairs.append(
            {
                "gt_index": g_idx,
                "pred_index": p_idx,
                "gt_start_s": gt.start_s,
                "gt_end_s": gt.end_s,
                "pred_event_id": pred.event_id,
                "pred_start_s": p_start,
                "pred_confirmed_s": pred.confirmed_s,
                "pred_end_s": p_end,
                "iou": iou_val,
            }
        )

    unmatched_gts = [
        {"gt_index": idx, "start_s": gts[idx].start_s, "end_s": gts[idx].end_s}
        for idx in range(len(gts))
        if idx not in matched_gt_indices
    ]
    unmatched_preds = [
        {
            "pred_index": idx,
            "event_id": preds[idx].event_id,
            "start_s": pred_spans[idx][0],
            "confirmed_s": preds[idx].confirmed_s,
            "end_s": pred_spans[idx][1],
        }
        for idx in range(len(preds))
        if idx not in matched_pred_indices
    ]

    tp = len(matched_pairs)
    fp = len(unmatched_preds)
    fn = len(unmatched_gts)
    precision = tp / (tp + fp) if (tp + fp) > 0 else None
    recall = tp / (tp + fn) if (tp + fn) > 0 else None
    if precision is not None and recall is not None and (precision + recall) > 0:
        f1 = 2.0 * precision * recall / (precision + recall)
    elif (tp + fp + fn) > 0:
        f1 = 0.0
    else:
        f1 = None

    return {
        "iou_threshold": float(iou_threshold),
        "gt_count": len(gts),
        "pred_count": len(preds),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "target_f1": TARGET_EVENT_F1,
        "target_met": (f1 >= TARGET_EVENT_F1) if f1 is not None else None,
        "matches": matched_pairs,
        "false_positives": unmatched_preds,
        "false_negatives": unmatched_gts,
    }


def _interval_overlap_seconds(
    base_intervals: list[tuple[float, float]],
    subtract_intervals: list[tuple[float, float]],
) -> float:
    merged_base = merge_intervals(base_intervals)
    merged_sub = merge_intervals(subtract_intervals)
    overlap = 0.0
    for b0, b1 in merged_base:
        for s0, s1 in merged_sub:
            if s1 <= b0:
                continue
            if s0 >= b1:
                break
            overlap += max(0.0, min(b1, s1) - max(b0, s0))
    return overlap


def evaluate_session_detection(
    snapshot: dict,
    pred_events: Iterable[Event | dict],
    gt_events: Iterable[GroundTruthEvent | dict],
    *,
    video_id: str | None = None,
    iou_threshold: float = 0.5,
    settings: Settings | None = None,
    frame_count: int | None = None,
    wall_elapsed_s: float | None = None,
    event_wall_latencies_s: dict[str, float] | None = None,
) -> dict:
    """Evaluate a single session/video output against GroundTruthEvents across F1, FP/h, FPS, and latency."""
    cfg = settings or Settings()
    vid = (video_id or snapshot.get("video_id") or snapshot.get("session_id") or "unknown").strip()
    typed_gts = [
        g if isinstance(g, GroundTruthEvent) else GroundTruthEvent.from_dict(g)
        for g in gt_events
    ]
    video_gts = [g for g in typed_gts if g.video_id == vid] if typed_gts else []
    typed_preds = [_coerce_predicted_event(e) for e in pred_events]

    study_s = float(snapshot.get("study_seconds", 0.0))
    setup_s = float(snapshot.get("setup_seconds", 0.0))
    break_s = float(snapshot.get("break_seconds", 0.0))
    obs_s = float(snapshot.get("observable_seconds", 0.0))
    unobs_s = float(snapshot.get("unobservable_seconds", max(0.0, study_s - obs_s)))
    pose_obs_s = float(snapshot.get("pose_observable_seconds", obs_s))
    session_end_s = setup_s + study_s + break_s

    calibration_succeeded = snapshot.get("baseline") is not None
    eye_obs_ratio = (obs_s / study_s) if study_s > 0.0 else None
    pose_obs_ratio = (pose_obs_s / study_s) if study_s > 0.0 else None

    # Normal / writing observable duration (exclude ground-truth positive intervals for each event type)
    explicit_normal_spans = [
        (g.start_s, g.end_s) for g in video_gts if g.event_type in ("normal", "writing")
    ]
    explicit_normal_s = merged_interval_seconds(explicit_normal_spans) if explicit_normal_spans else None

    type_thresholds = {
        "eye_closure_suspected": cfg.closure_seconds,
        "head_down": cfg.head_down_seconds,
    }
    wall_map = dict(event_wall_latencies_s or {})

    per_type: dict[str, dict] = {}
    all_alarm_latencies: list[float] = []
    all_timestamp_delays: list[float] = []

    for event_type in EVALUATED_EVENT_TYPES:
        gts_t = [g for g in video_gts if g.event_type == event_type]
        preds_t = [p for p in typed_preds if p.type == event_type]
        match_res = match_events_one_to_one(
            gts_t,
            preds_t,
            session_end_s=session_end_s if session_end_s > 0 else None,
            iou_threshold=iou_threshold,
        )

        # Estimate normal observable exposure for false-alarm rate denominator
        denom_base = pose_obs_s if event_type == "head_down" else obs_s
        gt_pos_seconds = merged_interval_seconds([(g.start_s, g.end_s) for g in gts_t])
        if explicit_normal_s is not None and explicit_normal_s > 0.0:
            normal_s = min(denom_base, explicit_normal_s) if denom_base > 0 else explicit_normal_s
        else:
            normal_s = max(0.0, denom_base - gt_pos_seconds)

        fp_count = match_res["fp"]
        fa_per_hour = (fp_count / (normal_s / 3600.0)) if normal_s > 0.0 else None
        small_sample = normal_s < RECOMMENDED_NORMAL_OBSERVABLE_SECONDS

        req_dur = type_thresholds[event_type]
        ts_delays: list[float] = []
        total_latencies: list[float] = []
        for pred in preds_t:
            condition_met_s = pred.condition_started_s + req_dur
            ts_delay = max(0.0, pred.confirmed_s - condition_met_s)
            proc_s = max(0.0, float(wall_map.get(pred.event_id, 0.0)))
            total_lat = ts_delay + proc_s
            ts_delays.append(ts_delay)
            total_latencies.append(total_lat)
            all_timestamp_delays.append(ts_delay)
            all_alarm_latencies.append(total_lat)

        for pair in match_res["matches"]:
            pair["gt_threshold_met_s"] = pair["gt_start_s"] + req_dur
            pair["gt_relative_confirmation_delay_s"] = pair["pred_confirmed_s"] - (
                pair["gt_start_s"] + req_dur
            )

        match_res.update(
            {
                "normal_observable_seconds": normal_s,
                "false_alarms_per_hour": fa_per_hour,
                "target_max_false_alarms_per_hour": TARGET_MAX_FALSE_ALARMS_PER_HOUR,
                "false_alarm_target_met": (
                    fa_per_hour <= TARGET_MAX_FALSE_ALARMS_PER_HOUR if fa_per_hour is not None else None
                ),
                "small_normal_sample_warning": small_sample,
                "mean_timestamp_delay_s": (sum(ts_delays) / len(ts_delays)) if ts_delays else None,
                "p95_timestamp_delay_s": _percentile_95(ts_delays),
                "mean_alarm_latency_s": (
                    sum(total_latencies) / len(total_latencies) if total_latencies else None
                ),
                "p95_alarm_latency_s": _percentile_95(total_latencies),
            }
        )
        per_type[event_type] = match_res

    mean_fps = None
    if frame_count is not None and wall_elapsed_s is not None and float(wall_elapsed_s) > 0.0:
        mean_fps = float(frame_count) / float(wall_elapsed_s)

    p95_lat = _percentile_95(all_alarm_latencies)
    return {
        "video_id": vid,
        "session_id": snapshot.get("session_id", vid),
        "calibration_succeeded": calibration_succeeded,
        "setup_seconds": setup_s,
        "study_seconds": study_s,
        "break_seconds": break_s,
        "observable_seconds": obs_s,
        "unobservable_seconds": unobs_s,
        "pose_observable_seconds": pose_obs_s,
        "eye_observability_ratio": eye_obs_ratio,
        "pose_observability_ratio": pose_obs_ratio,
        "processed_frames": frame_count,
        "wall_elapsed_seconds": wall_elapsed_s,
        "mean_fps": mean_fps,
        "target_min_fps": TARGET_MIN_MEAN_FPS,
        "fps_target_met": (mean_fps >= TARGET_MIN_MEAN_FPS) if mean_fps is not None else None,
        "overall_p95_timestamp_delay_s": _percentile_95(all_timestamp_delays),
        "overall_p95_alarm_latency_s": p95_lat,
        "target_max_p95_alarm_latency_s": TARGET_MAX_P95_ALARM_LATENCY_S,
        "latency_target_met": (
            p95_lat <= TARGET_MAX_P95_ALARM_LATENCY_S if p95_lat is not None else None
        ),
        "event_metrics": per_type,
    }


def aggregate_detection_evaluations(
    session_reports: Iterable[dict],
    *,
    split_leakage_errors: list[str] | None = None,
    is_synthetic_pipeline_check: bool = False,
) -> dict:
    """Aggregate per-video evaluation reports into corpus-level micro F1, FP/h, FPS, and P95 latency."""
    reports = list(session_reports)
    total_videos = len(reports)
    calib_ok = sum(1 for r in reports if r.get("calibration_succeeded"))
    total_study_s = sum(float(r.get("study_seconds", 0.0)) for r in reports)
    total_obs_s = sum(float(r.get("observable_seconds", 0.0)) for r in reports)
    total_unobs_s = sum(float(r.get("unobservable_seconds", 0.0)) for r in reports)
    total_pose_obs_s = sum(float(r.get("pose_observable_seconds", 0.0)) for r in reports)

    fps_frames = 0
    fps_wall = 0.0
    for r in reports:
        fc = r.get("processed_frames")
        we = r.get("wall_elapsed_seconds")
        if fc is not None and we is not None and float(we) > 0:
            fps_frames += int(fc)
            fps_wall += float(we)
    corpus_fps = (fps_frames / fps_wall) if fps_wall > 0.0 else None

    agg_events: dict[str, dict] = {}
    all_latencies: list[float] = []
    for event_type in EVALUATED_EVENT_TYPES:
        tp = sum(int(r["event_metrics"][event_type]["tp"]) for r in reports)
        fp = sum(int(r["event_metrics"][event_type]["fp"]) for r in reports)
        fn = sum(int(r["event_metrics"][event_type]["fn"]) for r in reports)
        gt_cnt = sum(int(r["event_metrics"][event_type]["gt_count"]) for r in reports)
        pred_cnt = sum(int(r["event_metrics"][event_type]["pred_count"]) for r in reports)
        normal_s = sum(float(r["event_metrics"][event_type]["normal_observable_seconds"]) for r in reports)

        precision = tp / (tp + fp) if (tp + fp) > 0 else None
        recall = tp / (tp + fn) if (tp + fn) > 0 else None
        if precision is not None and recall is not None and (precision + recall) > 0:
            f1 = 2.0 * precision * recall / (precision + recall)
        elif (tp + fp + fn) > 0:
            f1 = 0.0
        else:
            f1 = None

        fa_per_h = (fp / (normal_s / 3600.0)) if normal_s > 0.0 else None
        type_lats: list[float] = []
        for r in reports:
            em = r["event_metrics"][event_type]
            # Collect per-video p95 or reconstruct from matches + false_positives
            if em.get("p95_alarm_latency_s") is not None:
                type_lats.append(float(em["p95_alarm_latency_s"]))
                all_latencies.append(float(em["p95_alarm_latency_s"]))

        agg_events[event_type] = {
            "gt_count": gt_cnt,
            "pred_count": pred_cnt,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "target_f1": TARGET_EVENT_F1,
            "f1_target_met": (f1 >= TARGET_EVENT_F1) if f1 is not None else None,
            "normal_observable_seconds": normal_s,
            "false_alarms_per_hour": fa_per_h,
            "target_max_false_alarms_per_hour": TARGET_MAX_FALSE_ALARMS_PER_HOUR,
            "false_alarm_target_met": (
                fa_per_h <= TARGET_MAX_FALSE_ALARMS_PER_HOUR if fa_per_h is not None else None
            ),
            "small_normal_sample_warning": normal_s < RECOMMENDED_NORMAL_OBSERVABLE_SECONDS,
            "max_video_p95_alarm_latency_s": max(type_lats) if type_lats else None,
        }

    overall_p95 = _percentile_95(all_latencies)
    leak_errs = list(split_leakage_errors or [])
    return {
        "is_synthetic_pipeline_check": bool(is_synthetic_pipeline_check),
        "total_videos": total_videos,
        "calibration_success_count": calib_ok,
        "calibration_failure_count": total_videos - calib_ok,
        "calibration_failure_rate": (
            (total_videos - calib_ok) / total_videos if total_videos > 0 else None
        ),
        "split_leakage_errors": leak_errs,
        "total_study_seconds": total_study_s,
        "total_observable_seconds": total_obs_s,
        "total_unobservable_seconds": total_unobs_s,
        "total_pose_observable_seconds": total_pose_obs_s,
        "eye_observability_ratio": (total_obs_s / total_study_s) if total_study_s > 0 else None,
        "pose_observability_ratio": (
            (total_pose_obs_s / total_study_s) if total_study_s > 0 else None
        ),
        "total_processed_frames": fps_frames if fps_wall > 0 else None,
        "total_wall_elapsed_seconds": fps_wall if fps_wall > 0 else None,
        "mean_fps": corpus_fps,
        "target_min_fps": TARGET_MIN_MEAN_FPS,
        "fps_target_met": (corpus_fps >= TARGET_MIN_MEAN_FPS) if corpus_fps is not None else None,
        "p95_alarm_latency_s": overall_p95,
        "target_max_p95_alarm_latency_s": TARGET_MAX_P95_ALARM_LATENCY_S,
        "latency_target_met": (
            overall_p95 <= TARGET_MAX_P95_ALARM_LATENCY_S if overall_p95 is not None else None
        ),
        "event_metrics": agg_events,
        "videos": reports,
    }


def run_video_file_detection(
    video_path: str | Path,
    *,
    model_path: str | Path,
    video_id: str | None = None,
    settings: Settings | None = None,
    calibration_video_path: str | Path | None = None,
    calibration_start_s: float | None = None,
    max_frames: int | None = None,
) -> dict:
    """Run MediaPipe Face Landmarker + StudySession on an evaluation video and record timing/events."""
    import cv2
    import mediapipe as mp
    from .eyes import measure_frame

    v_path = Path(video_path)
    m_path = Path(model_path)
    if not m_path.is_file():
        raise RuntimeError(f"얼굴 모델 파일이 없습니다: {m_path}")
    if not v_path.is_file():
        raise RuntimeError(f"입력 영상 파일이 없습니다: {v_path}")

    cfg = settings or Settings()
    vid = (video_id or v_path.stem).strip()
    session = StudySession(settings=cfg, source="video", goal=vid)

    vision = mp.tasks.vision
    options = vision.FaceLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_buffer=m_path.read_bytes()),
        running_mode=vision.RunningMode.VIDEO,
        num_faces=1,
        min_face_detection_confidence=0.5,
        min_face_presence_confidence=0.5,
        min_tracking_confidence=0.5,
    )

    # Optional separate calibration clip so sleepy videos don't assume first 10s is alert
    if calibration_video_path:
        cal_path = Path(calibration_video_path)
        if not cal_path.is_file():
            raise RuntimeError(f"별도 보정 영상 파일이 없습니다: {cal_path}")
        with vision.FaceLandmarker.create_from_options(options) as cal_model:
            cal_cap = cv2.VideoCapture(str(cal_path))
            try:
                cal_fps = cal_cap.get(cv2.CAP_PROP_FPS)
                if not math.isfinite(cal_fps) or cal_fps <= 0:
                    cal_fps = 30.0
                cal_idx = 0
                last_cal_ms = -1
                cal_session = StudySession(settings=cfg, source="video", goal=f"{vid}-cal")
                while cal_session.baseline is None:
                    ok, frame = cal_cap.read()
                    if not ok:
                        break
                    if frame.shape[1] > 960:
                        frame = cv2.resize(
                            frame, (960, round(frame.shape[0] * 960 / frame.shape[1]))
                        )
                    media_ms = cal_cap.get(cv2.CAP_PROP_POS_MSEC)
                    fallback_ms = cal_idx * 1000.0 / cal_fps
                    ts_ms = (
                        round(media_ms)
                        if math.isfinite(media_ms) and media_ms > last_cal_ms
                        else round(fallback_ms)
                    )
                    ts_ms = max(last_cal_ms + 1, ts_ms)
                    last_cal_ms = ts_ms
                    cal_t = ts_ms / 1000.0
                    if calibration_start_s is not None and cal_t < float(calibration_start_s):
                        cal_idx += 1
                        continue
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    res = cal_model.detect_for_video(
                        mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), ts_ms
                    )
                    lms = res.face_landmarks[0] if res.face_landmarks else []
                    meas = measure_frame(
                        cal_session.session_id,
                        cal_t,
                        lms,
                        frame.shape[1],
                        frame.shape[0],
                        pose_measurer=cal_session.pose_measurer,
                    )
                    cal_session.step_measurement(meas)
                    cal_idx += 1
                if cal_session.baseline is not None:
                    session.baseline = cal_session.baseline
                    session.pitch_baseline = cal_session.pitch_baseline
                    session.phase = "studying"
                    session.calibration_message = "complete"
            finally:
                cal_cap.release()

    frame_count = 0
    current_t = 0.0
    last_mp_ms = -1
    event_wall_latencies: dict[str, float] = {}
    seen_event_ids: set[str] = set()
    wall_started = time.perf_counter()

    with vision.FaceLandmarker.create_from_options(options) as model:
        capture = cv2.VideoCapture(str(v_path))
        try:
            if not capture.isOpened():
                raise RuntimeError(f"영상을 열지 못했습니다: {v_path}")
            source_fps = capture.get(cv2.CAP_PROP_FPS)
            if not math.isfinite(source_fps) or source_fps <= 0:
                raise RuntimeError(f"영상의 FPS 시간 정보를 읽지 못했습니다: {v_path}")

            while True:
                ok, frame = capture.read()
                if not ok:
                    if frame_count == 0:
                        raise RuntimeError(f"영상에서 첫 프레임을 읽지 못했습니다: {v_path}")
                    break
                frame_t0 = time.perf_counter()
                if frame.shape[1] > 960:
                    frame = cv2.resize(
                        frame, (960, round(frame.shape[0] * 960 / frame.shape[1]))
                    )
                media_ms = capture.get(cv2.CAP_PROP_POS_MSEC)
                fallback_ms = frame_count * 1000.0 / source_fps
                ts_ms = (
                    round(media_ms)
                    if math.isfinite(media_ms) and media_ms > last_mp_ms
                    else round(fallback_ms)
                )
                ts_ms = max(last_mp_ms + 1, ts_ms)
                last_mp_ms = ts_ms
                current_t = ts_ms / 1000.0

                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                res = model.detect_for_video(
                    mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), ts_ms
                )
                lms = res.face_landmarks[0] if res.face_landmarks else []
                if (
                    calibration_start_s is not None
                    and session.baseline is None
                    and current_t < float(calibration_start_s)
                ):
                    # Hold calibration until designated open-eye frontal segment begins
                    session.step(current_t, None, None, eye_valid=False, pose_valid=False)
                else:
                    meas = measure_frame(
                        session.session_id,
                        current_t,
                        lms,
                        frame.shape[1],
                        frame.shape[0],
                        pose_measurer=session.pose_measurer,
                    )
                    triggered = session.step_measurement(meas)
                    frame_proc_s = max(0.0, time.perf_counter() - frame_t0)
                    if triggered:
                        for ev in session.events:
                            if ev.event_id not in seen_event_ids:
                                seen_event_ids.add(ev.event_id)
                                event_wall_latencies[ev.event_id] = frame_proc_s

                frame_count += 1
                if max_frames is not None and frame_count >= int(max_frames):
                    break
        finally:
            capture.release()

    wall_elapsed_s = max(1e-9, time.perf_counter() - wall_started)
    session.finish(current_t, "video_end")
    return {
        "video_id": vid,
        "snapshot": session.snapshot(),
        "events": session.event_rows(),
        "frame_count": frame_count,
        "wall_elapsed_seconds": wall_elapsed_s,
        "event_wall_latencies_s": event_wall_latencies,
    }


def load_saved_predictions(path: str | Path) -> list[dict]:
    """Load saved session snapshots + events from exported JSON file/folder or SQLite DB."""
    from .storage import SessionStore

    target = Path(path)
    loaded: list[dict] = []
    if target.is_dir():
        for json_file in sorted(target.glob("*.json")):
            data = json.loads(json_file.read_text(encoding="utf-8"))
            snap = data.get("summary") or data.get("session") or data
            events = data.get("events", [])
            vid = str(snap.get("goal") or snap.get("session_id") or json_file.stem)
            loaded.append({"video_id": vid, "snapshot": snap, "events": events})
        return loaded

    if target.suffix.lower() in (".sqlite3", ".db", ".sqlite"):
        store = SessionStore(target)
        try:
            for item in store.list_sessions(limit=500):
                sid = item["session_id"]
                summary_dict, events = store.read(sid)
                vid = str(summary_dict.get("goal") or sid)
                loaded.append(
                    {
                        "video_id": vid,
                        "snapshot": summary_dict,
                        "events": events,
                    }
                )
        finally:
            store.close()
        return loaded

    payload = json.loads(target.read_text(encoding="utf-8"))
    items = payload if isinstance(payload, list) else payload.get("sessions", [payload])
    for entry in items:
        snap = entry.get("snapshot") or entry.get("summary") or entry.get("session") or entry
        events = entry.get("events", [])
        vid = str(entry.get("video_id") or snap.get("goal") or snap.get("session_id") or target.stem)
        loaded.append(
            {
                "video_id": vid,
                "snapshot": snap,
                "events": events,
                "frame_count": entry.get("frame_count"),
                "wall_elapsed_seconds": entry.get("wall_elapsed_seconds"),
                "event_wall_latencies_s": entry.get("event_wall_latencies_s"),
            }
        )
    return loaded


def build_synthetic_detection_demo() -> tuple[list[dict], list[GroundTruthEvent]]:
    """Build a deterministic synthetic 15-FPS session + GT annotations to verify the T11 pipeline."""
    cfg = Settings()
    session = StudySession(settings=cfg, source="video", goal="synthetic-desk-check-01")
    dt = 1.0 / 15.0
    total_s = 70.0
    steps = int(round(total_s / dt))
    wall_latencies: dict[str, float] = {}
    seen_ids: set[str] = set()

    for idx in range(steps + 1):
        t = round(idx * dt, 6)
        ear = 0.30
        pitch = 2.0
        # Eye closure #1: [15.0s, 18.2s] -> recovers for 1s at 18.2s
        if 15.0 <= t < 18.2:
            ear = 0.14
        # Short blink at [24.0s, 24.3s] -> must NOT trigger
        elif 24.0 <= t < 24.3:
            ear = 0.14
        # Head-down writing #1: [30.0s, 35.0s] -> pitch 25 deg, eyes slightly lowered but open
        if 30.0 <= t < 35.0:
            pitch = 25.0
            ear = 0.24
        # Eye closure #2: [48.0s, 51.0s]
        if 48.0 <= t < 51.0:
            ear = 0.13

        triggered = session.step(t, ear, pitch, eye_valid=True, pose_valid=True)
        if triggered:
            for ev in session.events:
                if ev.event_id not in seen_ids:
                    seen_ids.add(ev.event_id)
                    wall_latencies[ev.event_id] = 0.018

    session.finish(total_s, "video_end")
    gts = [
        GroundTruthEvent(
            video_id="synthetic-desk-check-01",
            event_type="eye_closure_suspected",
            start_s=15.0,
            end_s=18.2,
            annotator="synthetic_pipeline",
            reviewed=True,
        ),
        GroundTruthEvent(
            video_id="synthetic-desk-check-01",
            event_type="head_down",
            start_s=30.0,
            end_s=35.0,
            annotator="synthetic_pipeline",
            reviewed=True,
        ),
        GroundTruthEvent(
            video_id="synthetic-desk-check-01",
            event_type="eye_closure_suspected",
            start_s=48.0,
            end_s=51.0,
            annotator="synthetic_pipeline",
            reviewed=True,
        ),
    ]
    pred_bundle = [
        {
            "video_id": "synthetic-desk-check-01",
            "snapshot": session.snapshot(),
            "events": session.event_rows(),
            "frame_count": steps + 1,
            "wall_elapsed_seconds": (steps + 1) * 0.020,
            "event_wall_latencies_s": wall_latencies,
        }
    ]
    return pred_bundle, gts


def _fmt_float(val: float | None, digits: int = 3, suffix: str = "") -> str:
    if val is None:
        return "측정 불가"
    return f"{val:.{digits}f}{suffix}"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "측정 불가"
    return f"{val * 100.0:.1f}%"


def format_detection_report_markdown(summary: dict) -> str:
    """Format an aggregate detection evaluation dict into a report-ready Korean Markdown summary."""
    lines: list[str] = []
    lines.append("# 눈 감김·고개 숙임 정량 평가 요약 (#11 / T11)")
    lines.append("")
    if summary.get("is_synthetic_pipeline_check"):
        lines.append(
            "> **주의:** 이 결과는 `--synthetic-demo` 합성 입력으로 평가 파이프라인 계산을 검증한 것이며, 실제 카메라·공개 영상 감지 정확도 실측값이 아닙니다."
        )
        lines.append("")

    if summary.get("split_leakage_errors"):
        lines.append(
            f"> **분할 경고:** 참가자·원본 영상 중복 검출 — `{', '.join(summary['split_leakage_errors'])}`"
        )
        lines.append("")

    eye = summary["event_metrics"]["eye_closure_suspected"]
    head = summary["event_metrics"]["head_down"]

    lines.append("## 1. 유형별 이벤트 감지 정확도 (`IoU ≥ 0.5` 일대일 매칭)")
    lines.append("")
    lines.append(
        "| 이벤트 유형 | 정답 수 | 예측 수 | TP | FP | FN | 정밀도 (Precision) | 재현율 (Recall) | F1 (목표 ≥ 0.85) | 정상 관측 시간 | 시간당 오경보 (목표 ≤ 2회/h) |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for label, em in (("눈 감김 의심 (`eye_closure_suspected`)", eye), ("고개 숙임 (`head_down`)", head)):
        fa_str = _fmt_float(em["false_alarms_per_hour"], 2, "회/h")
        if em["small_normal_sample_warning"] and em["false_alarms_per_hour"] is not None:
            fa_str += " *(60분 미만 표본)*"
        lines.append(
            f"| {label} | {em['gt_count']} | {em['pred_count']} | {em['tp']} | {em['fp']} | {em['fn']} "
            f"| {_fmt_float(em['precision'], 3)} | {_fmt_float(em['recall'], 3)} | **{_fmt_float(em['f1'], 3)}** "
            f"| {_fmt_float(em['normal_observable_seconds'], 1, '초')} | {fa_str} |"
        )

    lines.append("")
    lines.append("## 2. 실시간 처리 속도·알람 지연·관측 가능 비율")
    lines.append("")
    lines.append("| 지표 | 실측값 | 계획서 목표 | 충족 여부 |")
    lines.append("|---|---:|---:|---|")
    lines.append(
        f"| 평가 영상 수 / 보정 실패율 | {summary['total_videos']}개 / {_fmt_pct(summary['calibration_failure_rate'])} | 보정 실패·미측정 별도 보고 | 기록 완료 |"
    )
    lines.append(
        f"| 전체 공부 시간 / 눈 관측률 / 자세 관측률 | {_fmt_float(summary['total_study_seconds'], 1, '초')} / {_fmt_pct(summary['eye_observability_ratio'])} / {_fmt_pct(summary['pose_observability_ratio'])} | 미검출 제외 없이 함께 보고 | 기록 완료 |"
    )
    fps_ok = summary.get("fps_target_met")
    fps_badge = "통과" if fps_ok is True else ("미달" if fps_ok is False else "미측정")
    lines.append(
        f"| 평균 처리 속도 (FPS) | {_fmt_float(summary['mean_fps'], 2, ' FPS')} | ≥ 10.0 FPS | {fps_badge} |"
    )
    lat_ok = summary.get("latency_target_met")
    lat_badge = "통과" if lat_ok is True else ("미달" if lat_ok is False else "미측정")
    lines.append(
        f"| 알람 지연 P95 *(지속 조건 충족 시점 기준)* | {_fmt_float(summary['p95_alarm_latency_s'], 3, '초')} | ≤ 1.000초 | {lat_badge} |"
    )
    lines.append("")
    return "\n".join(lines)
