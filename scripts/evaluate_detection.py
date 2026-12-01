"""CLI tool for quantitative eye-closure & head-down detection evaluation (Issue #11 / T11)."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from study_coach.detection_eval import (
    aggregate_detection_evaluations,
    build_synthetic_detection_demo,
    evaluate_session_detection,
    format_detection_report_markdown,
    load_ground_truth_annotations,
    load_saved_predictions,
    load_video_manifest,
    run_video_file_detection,
    validate_subject_split_disjoint,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="눈 감김·고개 숙임 정량 평가 도구 (IoU≥0.5 이벤트 F1, 정상 구간 시간당 오경보, FPS, 알람 지연 P95)"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--video", type=Path, help="단일 시험 영상 파일 경로")
    mode.add_argument("--manifest", type=Path, help="평가 영상 목록 파일(CSV/JSONL/JSON, docs/datasets.md 양식)")
    mode.add_argument(
        "--predictions",
        type=Path,
        help="이미 실행·저장된 세션 결과 경로 (SQLite DB, 내보낸 JSON 폴더, 또는 JSON 파일)",
    )
    mode.add_argument(
        "--synthetic-demo",
        action="store_true",
        help="실제 영상 없이 합성 15FPS 시나리오로 평가 계산·리포트 파이프라인 동작 검증",
    )

    parser.add_argument(
        "--annotations",
        type=Path,
        help="사람이 표기한 정답 구간 파일 경로 (CSV/JSONL/JSON: video_id,event_type,start_s,end_s,annotator,reviewed)",
    )
    parser.add_argument("--video-id", default="", help="--video 실행 시 정답 파일과 매칭할 video_id (기본: 파일명)")
    parser.add_argument("--split", default="", help="--manifest 실행 시 평가할 분할 이름 (예: test)")
    parser.add_argument(
        "--calibration-video",
        type=Path,
        help="--video 실행 시 별도 정면·눈뜸 보정 영상 경로 (졸린 영상 첫 10초가 정상이 아닐 때 사용)",
    )
    parser.add_argument(
        "--calibration-start-s",
        type=float,
        default=None,
        help="영상 내 정면·눈뜸 보정을 시작할 시각(초)",
    )
    parser.add_argument("--max-frames", type=int, default=None, help="영상당 최대 처리 프레임 수 제한")
    parser.add_argument("--iou-threshold", type=float, default=0.5, help="이벤트 일대일 매칭 최소 IoU (기본 0.5)")
    parser.add_argument(
        "--model",
        type=Path,
        default=ROOT / "models" / "face_landmarker.task",
        help="MediaPipe Face Landmarker 모델 경로",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "data" / "private" / "detection_eval",
        help="평가 요약 JSON 및 마크다운 표 저장 폴더",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if not args.synthetic_demo and not args.annotations:
        print("--video, --manifest, --predictions 실행 시에는 --annotations 정답 파일이 필요합니다.", file=sys.stderr)
        return 2

    try:
        leakage_errors: list[str] = []
        is_synthetic = False

        if args.synthetic_demo:
            is_synthetic = True
            pred_bundles, gt_events = build_synthetic_detection_demo()
        else:
            gt_events = load_ground_truth_annotations(args.annotations)
            if args.video:
                vid = args.video_id.strip() or args.video.stem
                bundle = run_video_file_detection(
                    args.video,
                    model_path=args.model,
                    video_id=vid,
                    calibration_video_path=args.calibration_video,
                    calibration_start_s=args.calibration_start_s,
                    max_frames=args.max_frames,
                )
                pred_bundles = [bundle]
            elif args.manifest:
                manifest_items = load_video_manifest(args.manifest)
                leakage_errors = validate_subject_split_disjoint(manifest_items)
                if leakage_errors:
                    print(f"참가자·원본 영상 분할 중복 감지: {leakage_errors}", file=sys.stderr)
                    return 1
                selected = [
                    it for it in manifest_items if not args.split or it.split == args.split
                ]
                if not selected:
                    print("선택된 분할에 해당하는 평가 영상이 없습니다.", file=sys.stderr)
                    return 1
                pred_bundles = []
                manifest_dir = args.manifest.resolve().parent
                for item in selected:
                    v_path = Path(item.path)
                    if not v_path.is_absolute():
                        candidate = (ROOT / v_path) if (ROOT / v_path).exists() else (manifest_dir / v_path)
                        v_path = candidate
                    cal_v = None
                    if item.calibration_video_path:
                        cv_p = Path(item.calibration_video_path)
                        cal_v = cv_p if cv_p.is_absolute() else (
                            (ROOT / cv_p) if (ROOT / cv_p).exists() else (manifest_dir / cv_p)
                        )
                    pred_bundles.append(
                        run_video_file_detection(
                            v_path,
                            model_path=args.model,
                            video_id=item.video_id,
                            calibration_video_path=cal_v,
                            calibration_start_s=item.calibration_start_s,
                            max_frames=args.max_frames,
                        )
                    )
            else:
                pred_bundles = load_saved_predictions(args.predictions)
                if not pred_bundles:
                    print(f"저장된 세션 예측 결과를 찾지 못했습니다: {args.predictions}", file=sys.stderr)
                    return 1

        session_reports = [
            evaluate_session_detection(
                bundle["snapshot"],
                bundle["events"],
                gt_events,
                video_id=bundle["video_id"],
                iou_threshold=args.iou_threshold,
                frame_count=bundle.get("frame_count"),
                wall_elapsed_s=bundle.get("wall_elapsed_seconds"),
                event_wall_latencies_s=bundle.get("event_wall_latencies_s"),
            )
            for bundle in pred_bundles
        ]

        summary = aggregate_detection_evaluations(
            session_reports,
            split_leakage_errors=leakage_errors,
            is_synthetic_pipeline_check=is_synthetic,
        )
        markdown_text = format_detection_report_markdown(summary)

        out_dir = Path(args.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path = out_dir / "detection_evaluation_summary.json"
        md_path = out_dir / "detection_evaluation_report.md"
        json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(markdown_text, encoding="utf-8")

        print(f"감지 정량 평가 완료 (영상 {summary['total_videos']}개): {json_path}")
        print(f"마크다운 요약 표 저장: {md_path}")
        print(markdown_text)
    except Exception as exc:
        print(f"감지 평가 실패: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
