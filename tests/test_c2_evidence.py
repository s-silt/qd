"""Check the frozen C2 measurements without requiring a GPU or an inference runtime."""

import hashlib
import json
import math
from datetime import datetime
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "rd_colab" / "c2_har_sniffer" / "results"


def read(name):
    return json.loads((RESULTS / name).read_bytes())


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def test_blind_cohort_and_frozen_candidate():
    protocol = read("robust-protocol.json")
    freeze = read("robust-freeze.json")
    training = read("robust-training.json")
    ood = read("robust-ood.json")
    assert datetime.fromisoformat(protocol["registered_utc"]) < datetime.fromisoformat(freeze["frozen_utc"])
    assert digest(ood["seed_revealed_after_freeze"].encode("ascii")) == protocol["seed_commitment_sha256"]
    assert digest((RESULTS / "robust-protocol.json").read_bytes()) == freeze["protocol_sha256"] == ood["protocol_sha256"]
    assert digest((RESULTS / "robust-training.json").read_bytes()) == freeze["training_record_sha256"]
    assert ood["models"]["robust"]["model_sha256"] == training["model_sha256"] == freeze["model_sha256"]
    assert 0 < ood["opaque_rows"] < ood["rows"] == protocol["rows"]
    assert ood["sites"] == protocol["sites"] and ood["real_world_false_negative_rate"] is None
    assert ood["fit_rows_excluded"] == training["development_membership"]["unique_features"]
    assert ood["fit_groups_excluded"] == training["development_membership"]["unique_groups"]
    supports = []
    for model in ood["models"].values():
        opaque = model["opaque"]
        cm = opaque["confusion_matrix"]
        support = [sum(row) for row in cm]
        supports.append(support)
        assert sum(support) == ood["opaque_rows"]
        assert opaque["noise_as_refresh"] == cm[0][2]
        assert opaque["noise_as_refresh_rate"] == pytest.approx(cm[0][2] / support[0])
        f1 = [2 * cm[i][i] / (support[i] + sum(row[i] for row in cm)) for i in (2, 3)]
        assert opaque["positive_macro_f1"] == pytest.approx(sum(f1) / 2)
    assert all(s == supports[0] for s in supports)
    assert ood["quality_gate_passed"] == (ood["models"]["robust"]["opaque"]["positive_macro_f1"] >= .92)


def test_latency_gate_recomputes_from_all_public_calls():
    cpu = read("robust-cpu.json")
    assert cpu["model"]["sha256"] == read("robust-freeze.json")["model_sha256"]
    assert cpu["input_sha256"] == read("robust-protocol.json")["timing_corpus_sha256"]
    assert cpu["affinity"]["pinned_to"] == [0]
    assert cpu["runtime"]["intra_op_threads"] == cpu["runtime"]["inter_op_threads"] == 1
    assert cpu["runtime"]["providers"] == ["CPUExecutionProvider"]
    assert cpu["warmup_per_size_per_process"] == 10
    assert len(cpu["repetitions"]) == 3
    samples = []
    for run in cpu["repetitions"]:
        raw = run["public_500_wall_ns"]
        assert len(raw) == 150 and min(raw) > 0
        batch = run["latency_by_batch"]["500"]
        assert sum(batch["prediction_counts"].values()) == 500 * len(raw)
        assert batch["public_class_counts_ms"]["p99"] == sorted(raw)[math.ceil(.99 * len(raw)) - 1] / 1e6
        samples.extend(raw)
    p99 = sorted(samples)[math.ceil(.99 * len(samples)) - 1]
    assert p99 == cpu["pooled_public_500_p99_ns"]
    assert cpu["latency_gate_passed"] == (cpu["registered_host"] and p99 < 15_000_000)
