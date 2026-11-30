"""Real-duration exact-window fixture: local rendering only, no payment or delivery."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from aame.pilot_preflight import preflight
from aame.video import VideoError, produce, verify_render


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class ExactWindowRenderBenchmark(unittest.TestCase):
    def test_single_clip_real_duration_from_immutable_plan(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            source = root / "source.mp4"
            transcript = root / "captions.json"
            output = root / "approved.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin",
                 "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24",
                 "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                 "-t", "42", "-threads", "2", "-c:v", "libx264",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
                check=True, timeout=60)
            # Six consecutive five-second cues bounded by excluded source moments.
            cues = [{"start_ms": start, "end_ms": start + 5000,
                     "text": f"Synthetic approved caption {i + 1}."}
                    for i, start in enumerate(range(5000, 35000, 5000))]
            transcript.write_text(json.dumps(cues), encoding="utf-8")
            source_hash, transcript_hash = digest(source), digest(transcript)
            started = time.perf_counter()
            planned = preflight(root / "pilot.sqlite", root, source.name, transcript.name,
                order_ref="fixture-only", agreement_version="fixture-v1",
                destination_ref="fixture-private", expected_source_sha256=source_hash,
                expected_transcript_sha256=transcript_hash, count=1, amount_cents=2500,
                requested_windows=[(5000, 35000)], excluded_windows=[(0, 5000), (35000, 42000)])
            preflight_seconds = time.perf_counter() - started
            plan = planned["plan"]
            self.assertEqual(plan["windows"], [[5000, 35000]])
            self.assertFalse(planned["checkout_authorized"])
            self.assertFalse(planned["cash_verified"])
            render_args = dict(expected_source_sha256=plan["source_sha256"],
                expected_transcript_sha256=plan["transcript_sha256"],
                minimum_ms=plan["minimum_ms"], maximum_ms=plan["maximum_ms"],
                excluded_windows=plan["excluded_windows"], selected_window=plan["windows"][0])
            rejected = root / "rejected.mp4"
            with self.assertRaises(VideoError):
                produce(root, source.name, transcript.name, rejected,
                        **dict(render_args, expected_transcript_sha256="0" * 64))
            self.assertFalse(rejected.exists())
            started = time.perf_counter()
            receipt = produce(root, source.name, transcript.name, output, **render_args)
            render_seconds = time.perf_counter() - started
            self.assertEqual((receipt.start_ms, receipt.end_ms), (5000, 35000))
            self.assertEqual(receipt.output_sha256, digest(output))
            self.assertTrue(verify_render(output, receipt))
            # Refuse overwriting a previously verified artifact.
            with self.assertRaises(VideoError):
                produce(root, source.name, transcript.name, output, **render_args)
            self.assertEqual(receipt.output_sha256, digest(output))
            print(json.dumps({"benchmark": "synthetic_exact_30s_single_window",
                "source_bytes": source.stat().st_size, "output_bytes": output.stat().st_size,
                "preflight_seconds": round(preflight_seconds, 3),
                "render_and_technical_qa_seconds": round(render_seconds, 3),
                "cash_verified": False, "live_enabled": False,
                "commercial_quality_measured": False,
                "delivery_transport_measured": False, "owner_labor_measured": False}))
