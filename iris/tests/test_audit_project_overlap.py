"""Testes unitários para o auditor de sobreposição e linhagem de projetos."""

import csv
import sqlite3
from pathlib import Path

from scripts.audit_project_overlap import (
    export_reports,
    run_audit,
    separate_files_to_subfolders,
)


def _create_central_db(projects_dir: Path, projects: list[tuple[str, str, str]]) -> None:
    db_path = projects_dir / "iris_central.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                name TEXT PRIMARY KEY,
                source_path TEXT,
                current_stage_id TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO projects (name, source_path, current_stage_id) VALUES (?, ?, ?)",
            projects,
        )
        conn.commit()


def _create_project_db(
    projects_dir: Path,
    name: str,
    rows: list[tuple],
    legacy_schema: bool = False,
) -> None:
    db_path = projects_dir / f"{name}.db"
    with sqlite3.connect(db_path) as conn:
        if legacy_schema:
            conn.execute(
                """
                CREATE TABLE items (
                    original_path TEXT PRIMARY KEY,
                    staging_path TEXT,
                    status TEXT,
                    file_size_bytes INTEGER,
                    file_hash TEXT
                )
                """
            )
            conn.executemany(
                "INSERT INTO items (original_path, staging_path, status, file_size_bytes, file_hash) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
        else:
            conn.execute(
                """
                CREATE TABLE items (
                    original_path TEXT PRIMARY KEY,
                    staging_path TEXT,
                    status TEXT,
                    file_size_bytes INTEGER,
                    file_hash TEXT,
                    category TEXT,
                    relative_dest_dir TEXT,
                    target_filename TEXT
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO items (
                    original_path, staging_path, status, file_size_bytes,
                    file_hash, category, relative_dest_dir, target_filename
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        conn.commit()


def test_audit_overlap_and_lineage_classification(tmp_path: Path):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    staging_root = tmp_path / "1_Entrada" / "2026-12-17_10-40_1" / "raw"

    _create_central_db(
        projects_dir,
        [
            ("2026-12-17_10-40_1", r"G:\1", "ingestion"),
            ("2026-11-10_22-57_F", r"F:\\", "organize"),
            ("2026-11-20_18-41_HD_EXTERNO_PROCESSAR", r"C:\1\HD_EXTERNO_PROCESSAR", "organize"),
            ("2026-11-15_10-00_Album_Youtube", r"C:\1\Album", "youtube"),
            ("2026-11-16_12-00_Sanitizacao", r"C:\1\Sanitizado", "sanitization"),
        ],
    )

    # 3 arquivos no projeto novo:
    # - a.jpg: match direto por hash no projeto youtube
    # - b.jpg: EXIF alterado antes da re-ingestão, mas rastreado pelo target_filename no projeto sanitization
    # - c.jpg: só aparece em projetos parados em `organize` (não processado ainda)
    # - d.jpg: nome genérico igual, mas hash diferente -> não deve dar falso positivo em lineage
    _create_project_db(
        projects_dir,
        "2026-12-17_10-40_1",
        [
            (r"G:\1\Viagem\a.jpg", str(staging_root / "Viagem" / "a.jpg"), "copied", 100, "hash_a", "", "", ""),
            (r"G:\1\Viagem\b.jpg", str(staging_root / "Viagem" / "b.jpg"), "copied", 200, "hash_b", "", "", ""),
            (r"G:\1\Outros\c.jpg", str(staging_root / "Outros" / "c.jpg"), "copied", 300, "hash_c", "", "", ""),
            (r"G:\1\Outros\IMG_0001.jpg", str(staging_root / "Outros" / "IMG_0001.jpg"), "copied", 400, "hash_d", "", "", ""),
        ],
    )

    iris_name_b = "2016-07-20_10-00-00_Canon_SX60_16MP_4608x3456_24mm_f4_1-100s_ISO100_b.jpg"
    _create_project_db(
        projects_dir,
        "2026-11-10_22-57_F",
        [
            (r"F:\Viagem\a.jpg", r"C:\old\a.jpg", "organized", 100, "hash_a", "avulsa", r"2_AlbunsDatas\2016\07\20", "2016-07-20_09-00-00_Cam_a.jpg"),
            (r"F:\Viagem\b.jpg", r"C:\old\b.jpg", "organized", 200, "hash_b", "avulsa", r"2_AlbunsDatas\2016\07\20", iris_name_b),
            (r"F:\Outros\c.jpg", r"C:\old\c.jpg", "organized", 300, "hash_c", "avulsa", r"2_AlbunsDatas\2016\08\01", "2016-08-01_12-00-00_Cam_c.jpg"),
            (r"F:\Outros\IMG_0001.jpg", r"C:\old\d.jpg", "organized", 400, "hash_d", "avulsa", r"2_AlbunsDatas\2016\08\01", "IMG_0001.jpg"),
            (r"F:\$RECYCLE.BIN\S-1-5\trash.jpg", r"C:\old\trash.jpg", "organized", 50, "hash_trash", "rajada", r"2_AlbunsDatas\2026\11\10", "trash.jpg"),
        ],
    )

    _create_project_db(
        projects_dir,
        "2026-11-20_18-41_HD_EXTERNO_PROCESSAR",
        [
            (r"C:\1\HD_EXTERNO_PROCESSAR\c.jpg", r"C:\mid\c.jpg", "organized", 300, "hash_c", "avulsa", r"2_AlbunsDatas\2016\08\01", "2016-08-01_12-00-00_Cam_c.jpg"),
        ],
    )

    _create_project_db(
        projects_dir,
        "2026-11-15_10-00_Album_Youtube",
        [
            (r"C:\1\Album\a.jpg", r"C:\yt\a.jpg", "organized", 100, "hash_a"),
            (r"C:\1\Album\IMG_0001.jpg", r"C:\yt\IMG_0001.jpg", "organized", 999, "hash_other"),
        ],
        legacy_schema=True,
    )

    _create_project_db(
        projects_dir,
        "2026-11-16_12-00_Sanitizacao",
        [
            (rf"C:\1\Sanitizado\{iris_name_b}", r"C:\san\b.jpg", "organized", 205, "hash_b_exif_modified", "avulsa", r"2_AlbunsDatas\2016\07\20", iris_name_b),
        ],
    )

    result = run_audit(projects_dir, "2026-12-17_10-40_1", "2026-11-10_22-57_F")

    assert result.new_total_items == 4
    assert result.exact_hash_size_covered_count == 4
    assert result.exact_relpath_match_count == 4
    assert result.old_extra_recycle_bin_count == 1
    assert result.old_extra_other_count == 0
    assert result.processed_count == 2
    assert result.unprocessed_count == 2

    by_hash = {it.file_hash: it for it in result.items}
    assert by_hash["hash_a"].status_group == "ja_processados"
    assert by_hash["hash_a"].match_type == "hash_exact"
    assert "2026-11-15_10-00_Album_Youtube" in by_hash["hash_a"].final_projects

    assert by_hash["hash_b"].status_group == "ja_processados"
    assert by_hash["hash_b"].match_type == "filename_lineage"
    assert "2026-11-16_12-00_Sanitizacao" in by_hash["hash_b"].final_projects

    assert by_hash["hash_c"].status_group == "nao_processados"
    assert "2026-11-20_18-41_HD_EXTERNO_PROCESSAR" in by_hash["hash_c"].organize_only_projects

    assert by_hash["hash_d"].status_group == "nao_processados"


def test_export_reports_and_separate_subfolders(tmp_path: Path):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    base_dir = tmp_path / "1_Entrada" / "2026-12-17_10-40_1"
    raw_dir = base_dir / "raw"
    (raw_dir / "SubA").mkdir(parents=True)
    (raw_dir / "SubB").mkdir(parents=True)

    f1 = raw_dir / "SubA" / "f1.jpg"
    f2 = raw_dir / "SubB" / "f2.jpg"
    f1.write_bytes(b"12345")
    f2.write_bytes(b"678901")

    _create_central_db(
        projects_dir,
        [
            ("2026-12-17_10-40_1", r"G:\1", "ingestion"),
            ("2026-11-10_22-57_F", r"F:\\", "organize"),
            ("2026-11-18_00-00_YT", r"C:\1\YT", "youtube"),
        ],
    )
    _create_project_db(
        projects_dir,
        "2026-12-17_10-40_1",
        [
            (r"G:\1\SubA\f1.jpg", str(f1), "copied", 5, "h1", "", "", ""),
            (r"G:\1\SubB\f2.jpg", str(f2), "copied", 6, "h2", "", "", ""),
        ],
    )
    _create_project_db(
        projects_dir,
        "2026-11-10_22-57_F",
        [
            (r"F:\SubA\f1.jpg", r"C:\old\f1.jpg", "organized", 5, "h1", "avulsa", "2_AlbunsDatas", "2020-01-01_00-00-00_Cam_f1.jpg"),
            (r"F:\SubB\f2.jpg", r"C:\old\f2.jpg", "organized", 6, "h2", "avulsa", "2_AlbunsDatas", "2020-01-01_00-00-01_Cam_f2.jpg"),
        ],
    )
    _create_project_db(
        projects_dir,
        "2026-11-18_00-00_YT",
        [
            (r"C:\1\YT\f1.jpg", r"C:\yt\f1.jpg", "organized", 5, "h1", "avulsa", "2_AlbunsDatas", "2020-01-01_00-00-00_Cam_f1.jpg"),
        ],
    )

    result = run_audit(projects_dir, "2026-12-17_10-40_1", "2026-11-10_22-57_F")
    summary_path, proc_csv, unproc_csv = export_reports(result, base_dir)

    assert summary_path.exists()
    with open(proc_csv, encoding="utf-8-sig") as fp:
        proc_rows = list(csv.DictReader(fp))
    with open(unproc_csv, encoding="utf-8-sig") as fp:
        unproc_rows = list(csv.DictReader(fp))

    assert len(proc_rows) == 1
    assert proc_rows[0]["relative_path"] == r"SubA\f1.jpg"
    assert len(unproc_rows) == 1
    assert unproc_rows[0]["relative_path"] == r"SubB\f2.jpg"

    # Antes da separação física, os arquivos continuam intactos em raw/
    assert f1.exists() and f2.exists()

    stats = separate_files_to_subfolders(result, base_dir, raw_dir=raw_dir)
    assert stats["moved_processed"] == 1
    assert stats["moved_unprocessed"] == 1
    assert stats["errors"] == 0

    assert not f1.exists()
    assert not f2.exists()
    assert (base_dir / "ja_processados" / "SubA" / "f1.jpg").read_bytes() == b"12345"
    assert (base_dir / "nao_processados" / "SubB" / "f2.jpg").read_bytes() == b"678901"

    # Idempotência ao rodar novamente
    stats_again = separate_files_to_subfolders(result, base_dir, raw_dir=raw_dir)
    assert stats_again["already_in_destination"] == 2
    assert stats_again["errors"] == 0
