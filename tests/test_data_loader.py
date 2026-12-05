"""
Unit tests for data loader module.
"""

import os
import pytest
import pandas as pd
from src.data.loader import get_available_dataset_files, load_schema, load_vmtable, load_cpu_readings
import src.data.loader as data_loader

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_get_available_dataset_files():
    files_status = get_available_dataset_files(PROJECT_ROOT)
    assert isinstance(files_status, dict)
    assert "schema" in files_status
    assert "vmtable" in files_status
    assert files_status["schema"]["exists"] is True


def test_load_schema():
    schema_df, meta = load_schema(PROJECT_ROOT)
    assert schema_df is not None
    assert meta["loaded"] is True
    assert "filepattern" in schema_df.columns
    assert "content" in schema_df.columns


def test_load_vmtable_sample():
    vmtable_df, meta = load_vmtable(PROJECT_ROOT, sample_size=50)
    assert vmtable_df is not None
    assert meta["loaded"] is True
    assert meta["is_sample"] is True
    assert len(vmtable_df) == 50
    assert "vmid" in vmtable_df.columns
    assert "maxcpu" in vmtable_df.columns
    assert "vmcategory" in vmtable_df.columns


def test_load_cpu_readings_sample():
    cpu_df, meta = load_cpu_readings(PROJECT_ROOT, sample_size=50)
    if meta["loaded"]:
        assert cpu_df is not None
        assert len(cpu_df) == 50
        assert "timestamp" in cpu_df.columns
        assert "vmid" in cpu_df.columns
        assert "avgcpu" in cpu_df.columns


def test_load_cpu_readings_filters_targets_while_reading_chunks(tmp_path, monkeypatch):
    readings_path = tmp_path / "readings.csv"
    pd.DataFrame([
        [0, "vm_a", 1.0, 2.0, 1.5],
        [300, "vm_b", 2.0, 3.0, 2.5],
        [600, "vm_a", 3.0, 4.0, 3.5],
        [900, "vm_c", 4.0, 5.0, 4.5],
        [1200, "vm_a", 5.0, 6.0, 5.5],
    ]).to_csv(readings_path, header=False, index=False)

    monkeypatch.setattr(
        data_loader,
        "get_available_dataset_files",
        lambda base_dir: {
            "vm_cpu_readings_chunk1": {
                "exists": True,
                "path": str(readings_path),
                "size_mb": 0.01
            }
        }
    )

    cpu_df, metadata = load_cpu_readings(
        base_dir=str(tmp_path),
        sample_size=None,
        target_vm_ids=["vm_a", "vm_c"],
        chunk_size=2
    )

    assert cpu_df is not None
    assert list(cpu_df.columns) == ["timestamp", "vmid", "mincpu", "maxcpu", "avgcpu"]
    assert set(cpu_df["vmid"]) == {"vm_a", "vm_c"}
    assert len(cpu_df) == 4
    assert metadata["unique_vms_in_sample"] == 2
    assert metadata["record_count"] == 4


def test_load_cpu_readings_with_empty_targets_returns_no_rows(tmp_path, monkeypatch):
    readings_path = tmp_path / "readings.csv"
    pd.DataFrame([[0, "vm_a", 1.0, 2.0, 1.5]]).to_csv(
        readings_path, header=False, index=False
    )
    monkeypatch.setattr(
        data_loader,
        "get_available_dataset_files",
        lambda base_dir: {
            "vm_cpu_readings_chunk1": {
                "exists": True,
                "path": str(readings_path),
                "size_mb": 0.01
            }
        }
    )

    cpu_df, metadata = load_cpu_readings(
        base_dir=str(tmp_path),
        sample_size=None,
        target_vm_ids=[],
        chunk_size=2
    )

    assert cpu_df is not None
    assert cpu_df.empty
    assert list(cpu_df.columns) == ["timestamp", "vmid", "mincpu", "maxcpu", "avgcpu"]
    assert metadata["record_count"] == 0
