"""Synthetic timing and PCM data for the isolation evidence regressions."""

import copy


INSTANCE = "1" * 32
SESSION = "2" * 32
PROJECT = "3" * 32
JOB = INSTANCE + "-" + "4" * 32
ARTIFACT = "art1_" + "5" * 32


def recorded_bulk(harness, fixture):
    harness.create_bulk_fixture(fixture)
    expected, metrics = harness.pcm_waveform_oracle(fixture)
    digest = harness.common.sha256_bytes(expected)
    owner = {"instance_id": INSTANCE, "session_id": SESSION, "project_id": PROJECT, "job_id": JOB}
    activity = {"owner": owner, "submitted_monotonic": 98, "error": None, "events": []}

    def event(kind, seconds, **fields):
        activity["events"].append({"event": kind, "monotonic": [seconds, seconds + 0.001], **fields})

    event("ready", 99)
    event("worker_progress", 99.02, frame_count=0, sequence=1)
    for sample in range(32):
        event("capture_progress", 99.5 + sample * 0.4, frame_count=(sample + 1) * 10240)
    event("sealed", 112.3, frame_count=harness.BULK_FRAMES)
    event("worker_progress", 112.4, frame_count=harness.BULK_FRAMES, sequence=13)
    event("finished", 112.5, byte_count=len(expected), sha256=digest)
    event("terminal", 112.6, state="completed")

    rpc_observations = []
    for slot in range(harness.TARGET_SAMPLES):
        due = 101 + slot * harness.INTERVAL_MS / 1000
        rpc_observations.append({"scheduled": due, "started": due, "finished": due + 0.005, "ok": True})
    heartbeat_observations = [
        [1000 + slot, 500 + slot * harness.INTERVAL_MS / 1000]
        for slot in range(harness.TARGET_SAMPLES + 1)]
    heartbeat = [second[1] - first[1] for first, second in zip(heartbeat_observations, heartbeat_observations[1:])]
    rpc = [row["finished"] - row["started"] for row in rpc_observations]
    raw = {
        "scenario": harness.BULK_SCENARIO, "target_samples": harness.TARGET_SAMPLES,
        "interval_ms": harness.INTERVAL_MS, "warmup_samples": harness.WARMUP_SAMPLES,
        "missed": {"heartbeat": 0, "rpc": 0}, "errors": [],
        "heartbeat_observations": heartbeat_observations, "heartbeat_samples_seconds": heartbeat,
        "rpc_observations": rpc_observations, "rpc_samples_seconds": rpc,
        "worker_window": {"before": {"started": 100.9, "finished": 100.95, "host_monotonic": 499.9},
                          "after": {"started": 111.05, "finished": 111.1, "host_monotonic": 510.05}},
        "activity": activity, "job_id": JOB, "artifact_id": ARTIFACT,
        "readback": {
            "owner": dict(owner), "artifact_id": ARTIFACT, "sha256": digest, "byte_count": len(expected),
            "waveform_f32le_hex": expected.hex(), "pcm_oracle_f32le_hex": expected.hex(),
            "metrics": metrics, "pcm_oracle_metrics": copy.deepcopy(metrics),
            "absolute_tolerance": harness.BULK_PCM_TOLERANCE,
            "pcm_sha256": harness.common.sha256_file(fixture),
            "max_bin_errors_by_channel": [0.0] * harness.BULK_CHANNELS,
            "lease": {
                "lease_id": "lease1_" + "6" * 32, "renew_call": "ok", "released": True,
                "opened_expires_unix_ms": 1000, "renewed_expires_unix_ms": 2000,
                "ranges": [{"offset_bytes": offset, "byte_count": 65536,
                            "eof": offset + 65536 == len(expected)}
                           for offset in range(0, len(expected), 65536)],
            },
        },
    }
    raw["activity_intervals"] = harness.validate_bulk_activity(activity, raw)
    return raw
