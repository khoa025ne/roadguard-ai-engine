"""Private worker golden fixtures, strict admission and geometry checks."""
import copy
import hashlib
import json
import unittest
from pathlib import Path

from src.api.be_worker_contract import (
    ValidationError, validate_admission, canonical_admission, validate_result,
    normalized_bbox, seconds_to_ms, SOURCE_CLASSES,
)

FIXTURES = Path(__file__).resolve().parents[3] / "tests/fixtures/ai-worker-v1"


class WorkerContractTests(unittest.TestCase):
    def setUp(self):
        self.admission = json.loads((FIXTURES / "admission.json").read_text())

    def test_golden_admission_and_canonical_replay(self):
        self.assertEqual(validate_admission(self.admission), self.admission)
        reverse = dict(reversed(list(self.admission.items())))
        self.assertEqual(canonical_admission(reverse), canonical_admission(self.admission))
        changed = dict(self.admission, inputWidth=640)
        self.assertNotEqual(canonical_admission(changed), canonical_admission(self.admission))

    def test_reject_unknown_url_path_and_missing_keys(self):
        for name in ("url", "inputPath", "callbackUrl"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                validate_admission(dict(self.admission, **{name: "sensitive"}))
        for name in self.admission:
            payload = dict(self.admission)
            del payload[name]
            with self.subTest(name=name), self.assertRaises(ValidationError):
                validate_admission(payload)

    def test_strict_admission_negatives(self):
        cases = {"inputBytes": [True, 0, 9223372036854775808, "1", 1.0],
                 "inputWidth": [0, 16385], "maxFrames": [0, 10001],
                 "sampleFps": [False, 0, 31, float("nan"), float("inf")],
                 "checkpointSha256": ["A" * 64, "x" * 64],
                 "attemptId": ["../secret", "00000000-0000-0000-0000-000000000000"],
                 "configVersion": ["../config", "a" * 129],
                 "contractVersion": ["other"]}
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(ValidationError):
                    validate_admission(dict(self.admission, **{name: value}))

    def test_golden_v2_admission_matches_raw_sidecar_bytes(self):
        fixture = FIXTURES.with_name("ai-worker-v2")
        payload = json.loads((fixture / "admission.json").read_text())
        raw = (fixture / "telemetry.srt").read_bytes()
        normalized = validate_admission(payload)
        self.assertEqual(normalized, payload)
        self.assertEqual(normalized["telemetryInput"]["bytes"], len(raw))
        self.assertEqual(normalized["telemetryInput"]["sha256"], hashlib.sha256(raw).hexdigest())

    def test_v2_result_echoes_strict_telemetry_admission(self):
        sidecar = {"outcome": "EXTRACTED_VALID", "streamIndex": 2, "extractorVersion": "be-ffmpeg-dji-v1",
                   "sha256": "a" * 64, "bytes": 63}
        payload = dict(self.admission, contractVersion="rg-ai-worker-v2", telemetryInput=sidecar)
        self.assertEqual(validate_admission(payload), payload)
        result = json.loads((FIXTURES / "result.json").read_text())
        result.update(payload)
        artifact = {"artifactId": self.admission["jobId"], "mediaType": "application/x-subrip",
                    "sha256": sidecar["sha256"], "bytes": sidecar["bytes"]}
        result["telemetry"].update(source="EMBEDDED", outcome="EXTRACTED_VALID", streamIndex=2,
                                   extractorVersion="be-ffmpeg-dji-v1", srtArtifact=artifact)
        self.assertEqual(validate_result(result, payload), result)
        for invalid_telemetry in (dict(result["telemetry"], streamIndex=3),
                                  dict(result["telemetry"], source="PAIRED_SRT"),
                                  dict(result["telemetry"], srtArtifact=dict(artifact, sha256="b" * 64))):
            with self.subTest(telemetry=invalid_telemetry), self.assertRaises(ValidationError):
                validate_result(dict(result, telemetry=invalid_telemetry), payload)
        with self.assertRaises(ValidationError):
            validate_result(dict(result, telemetryInput=dict(sidecar, streamIndex=3)), payload)

    def test_v2_admission_requires_exact_telemetry_fields_and_integrity(self):
        sidecar = {"outcome": "EXTRACTED_VALID", "streamIndex": 2, "extractorVersion": "be-ffmpeg-dji-v1",
                   "sha256": "a" * 64, "bytes": 63}
        payload = dict(self.admission, contractVersion="rg-ai-worker-v2", telemetryInput=sidecar)
        for field in sidecar:
            with self.subTest(field=field), self.assertRaises(ValidationError):
                validate_admission(dict(payload, telemetryInput={key: sidecar[key] for key in sidecar if key != field}))
        for fields in ({"path": "item"}, {"streamIndex": None}, {"streamIndex": True}, {"streamIndex": -1},
                       {"sha256": None}, {"bytes": True}, {"bytes": 16 * 1024 * 1024 + 1},
                       {"extractorVersion": "other"}, {"outcome": "NO_SUBTITLE_STREAM"}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                validate_admission(dict(payload, telemetryInput=dict(sidecar, **fields)))
        with self.assertRaises(ValidationError):
            validate_admission(dict(self.admission, telemetryInput=sidecar))
        absent = dict(sidecar, outcome="NO_SUBTITLE_STREAM", streamIndex=None, bytes=None, sha256=None)
        self.assertEqual(validate_admission(dict(payload, telemetryInput=absent))["telemetryInput"], absent)

    def test_v2_paired_srt_provenance_has_no_embedded_stream(self):
        fixture = FIXTURES.with_name("ai-worker-v2")
        payload = json.loads((fixture / "admission.json").read_text())
        sidecar = dict(payload["telemetryInput"], source="PAIRED_SRT", streamIndex=None,
                       extractorVersion="be-paired-srt-v1")
        payload["telemetryInput"] = sidecar
        self.assertEqual(validate_admission(payload), payload)
        with self.assertRaises(ValidationError):
            validate_admission(dict(payload, telemetryInput=dict(sidecar, extractorVersion="be-ffmpeg-dji-v1")))
        result = json.loads((FIXTURES / "result.json").read_text())
        result.update(payload)
        artifact = {"artifactId": payload["jobId"], "mediaType": "application/x-subrip",
                    "sha256": sidecar["sha256"], "bytes": sidecar["bytes"]}
        result["telemetry"].update(source="PAIRED_SRT", outcome="EXTRACTED_VALID", streamIndex=None,
                                   extractorVersion=sidecar["extractorVersion"],
                                   sourceVideoSha256=payload["inputSha256"], srtArtifact=artifact)
        self.assertEqual(validate_result(result, payload), result)
        with self.assertRaises(ValidationError):
            validate_result(dict(result, telemetry=dict(result["telemetry"], source="EMBEDDED")), payload)
        for fields in ({"streamIndex": 2}, {"source": "EMBEDDED"}, {"source": None},
                       {"outcome": "NO_SUBTITLE_STREAM", "bytes": None, "sha256": None}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                validate_admission(dict(payload, telemetryInput=dict(sidecar, **fields)))

    def test_geometry_and_timestamp_conversion(self):
        self.assertEqual(normalized_bbox([100, 50, 300, 150], 1000, 500), [0.1, 0.1, 0.2, 0.2])
        self.assertEqual(seconds_to_ms(1.2345), 1235)
        for bbox in ([0, 0, 0, 1], [2, 0, 1, 1], [-1, 0, 1, 1], [0, 0, 1001, 1], [0, 0, float("nan"), 1]):
            with self.subTest(bbox=bbox), self.assertRaises(ValidationError):
                normalized_bbox(bbox, 1000, 500)
        for seconds in (-1, float("nan"), True):
            with self.assertRaises(ValidationError):
                seconds_to_ms(seconds)

    def test_golden_result_preserves_six_labels_and_identities(self):
        result = json.loads((FIXTURES / "result.json").read_text())
        self.assertEqual(validate_result(result, self.admission), result)
        self.assertEqual(set(d["sourceClass"] for d in result["detections"]), set(SOURCE_CLASSES))
        self.assertEqual(validate_result(copy.deepcopy(result), self.admission), result)

    def test_result_rejects_identity_geometry_class_and_artifact_mismatch(self):
        original = json.loads((FIXTURES / "result.json").read_text())
        changes = [("identity", "attemptId", self.admission["jobId"]),
                   ("detection", "sourceClass", "CRACK"),
                   ("detection", "confidence", 1.01),
                   ("detection", "timestampMs", 60001),
                   ("detection", "bbox", [0.9, 0, 0.2, 1]),
                   ("detection", "frameArtifactId", self.admission["jobId"])]
        for target, key, value in changes:
            result = copy.deepcopy(original)
            (result if target == "identity" else result["detections"][0])[key] = value
            with self.subTest(key=key), self.assertRaises(ValidationError):
                validate_result(result, self.admission)

    def test_malformed_json_types_always_raise_safe_validation_error(self):
        result = json.loads((FIXTURES / "result.json").read_text())
        result["detections"][0]["frameArtifactId"] = []
        with self.assertRaises(ValidationError):
            validate_result(result, self.admission)
        with self.assertRaises(ValidationError):
            validate_admission(dict(self.admission, sampleFps=10 ** 1000))

    def test_negative_fixture_mutations(self):
        negatives = json.loads((FIXTURES / "negative-admissions.json").read_text())
        for case in negatives:
            with self.subTest(name=case["name"]), self.assertRaises(ValidationError):
                validate_admission(dict(self.admission, **{case["field"]: case["value"]}))


if __name__ == "__main__":
    unittest.main()
