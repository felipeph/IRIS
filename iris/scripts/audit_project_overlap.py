#!/usr/bin/env python3
"""
Auditor de Linhagem e Sobreposição de Projetos (IRIS).

Compara um projeto recente de ingestão (`--new-project`) com um projeto base
anterior (`--old-project`) e rastreia todos os projetos posteriores nos bancos
SQLite do IRIS (`~/.iris/projects/*.db` e `iris_central.db`, sempre em modo
somente-leitura `?mode=ro`) para separar os arquivos entre:
  - `ja_processados`: presentes em projetos que avançaram além de `organize`
    (ex.: `sanitization`, `timelapse`, `video_edit`, `bird_*`, `astro_*`, `youtube`);
  - `nao_processados`: presentes apenas em etapas iniciais até `organize`
    (ou sem registro em projetos finais).

Por padrão executa apenas análise e gera relatórios (`audit_summary.md`,
`ja_processados.csv`, `nao_processados.csv`). Com `--apply-separation`, move
os arquivos de `raw/` para as subpastas `ja_processados/` e `nao_processados/`
preservando a estrutura relativa original.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPT_DIR = Path(__file__).resolve().parent
IRIS_ROOT = SCRIPT_DIR.parent
if str(IRIS_ROOT) not in sys.path:
    sys.path.insert(0, str(IRIS_ROOT))

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.core.cleanup import clean_empty_directories

console = Console()

PRE_FINAL_STAGES: Set[str] = {"", "ingestion", "cleanup", "planning", "organize"}
IRIS_TARGET_NAME_RE = re.compile(r"^(19|20)\d{2}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_")


@dataclass
class AuditedItem:
    original_path: str
    staging_path: str
    file_size_bytes: int
    file_hash: str
    relative_path: str = ""
    matched_in_old: bool = False
    old_relative_match: bool = False
    old_category: str = ""
    old_dest_dir: str = ""
    old_target_filename: str = ""
    status_group: str = "nao_processados"  # "ja_processados" | "nao_processados"
    match_type: str = "none"  # "hash_exact" | "filename_lineage" | "none"
    final_projects: List[str] = field(default_factory=list)
    final_stages: List[str] = field(default_factory=list)
    organize_only_projects: List[str] = field(default_factory=list)


@dataclass
class AuditResult:
    new_project: str
    old_project: str
    new_total_items: int
    new_distinct_hashes: int
    old_total_items: int
    old_distinct_hashes: int
    exact_hash_size_covered_count: int
    exact_relpath_match_count: int
    old_extra_recycle_bin_count: int
    old_extra_other_count: int
    items: List[AuditedItem]
    processed_count: int
    unprocessed_count: int
    processed_distinct_hashes: int
    unprocessed_distinct_hashes: int
    final_project_hits: Dict[str, int]


def open_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """Abre um banco SQLite em modo estritamente somente-leitura."""
    uri = db_path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def get_table_columns(conn: sqlite3.Connection, table_name: str) -> Set[str]:
    """Retorna o conjunto de colunas existentes em uma tabela."""
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {r[1] for r in rows}
    except sqlite3.OperationalError:
        return set()


def _strip_drive_or_root_prefix(path_str: str, source_root: str) -> str:
    """Extrai o caminho relativo normalizado removendo o prefixo da origem."""
    norm_path = path_str.replace("/", "\\")
    norm_root = source_root.replace("/", "\\").rstrip("\\")
    if norm_root and norm_path.lower().startswith(norm_root.lower() + "\\"):
        return norm_path[len(norm_root) + 1 :]
    if len(norm_path) >= 3 and norm_path[1:3] == ":\\":
        return norm_path[3:]
    return norm_path


def _extract_raw_relative_path(staging_path: str) -> str:
    """Extrai o caminho relativo a partir da pasta `raw` de staging."""
    norm = staging_path.replace("/", "\\")
    marker = "\\raw\\"
    idx = norm.lower().rfind(marker)
    if idx != -1:
        return norm[idx + len(marker) :]
    return Path(norm).name


def _detect_raw_dir(items: Sequence[AuditedItem], new_project: str) -> Optional[Path]:
    """Detecta o diretório `raw` comum dos itens do projeto novo."""
    for item in items:
        norm = item.staging_path.replace("/", "\\")
        marker = "\\raw\\"
        idx = norm.lower().rfind(marker)
        if idx != -1:
            return Path(norm[: idx + len("\\raw")])
    return None


def _is_iris_renamed_target(filename: str) -> bool:
    """Verifica se o nome segue o padrão único gerado pela etapa organize do IRIS."""
    return bool(filename and len(filename) >= 24 and IRIS_TARGET_NAME_RE.match(filename))


def load_central_metadata(central_db_path: Path) -> Tuple[Dict[str, dict], Set[str]]:
    """
    Lê metadados de projetos e identifica quais avançaram para estágios finais.

    Um projeto é considerado pós-organize quando seu `current_stage_id` não está
    em `PRE_FINAL_STAGES` ou quando possui artefatos nas tabelas centrais
    (`timelapses`, `edited_videos`, `astro_stacks`, `bird_identifications`).
    """
    projects_meta: Dict[str, dict] = {}
    central_artifact_projects: Set[str] = set()

    if not central_db_path.exists():
        return projects_meta, central_artifact_projects

    with open_sqlite_readonly(central_db_path) as conn:
        conn.row_factory = sqlite3.Row
        cols = get_table_columns(conn, "projects")
        if cols:
            for row in conn.execute("SELECT * FROM projects"):
                d = dict(row)
                projects_meta[d["name"]] = d

        for table in ("timelapses", "edited_videos", "astro_stacks", "bird_identifications"):
            if get_table_columns(conn, table):
                for (proj_name,) in conn.execute(
                    f"SELECT DISTINCT project_name FROM {table} WHERE project_name IS NOT NULL AND project_name != ''"
                ):
                    central_artifact_projects.add(proj_name)

    return projects_meta, central_artifact_projects


def is_final_processed_project(
    project_name: str,
    projects_meta: Dict[str, dict],
    central_artifact_projects: Set[str],
) -> Tuple[bool, str]:
    """Determina se um projeto representa processamento pós-organize."""
    meta = projects_meta.get(project_name, {})
    stage_id = str(meta.get("current_stage_id") or "").strip()
    if stage_id and stage_id not in PRE_FINAL_STAGES:
        return True, stage_id
    if project_name in central_artifact_projects:
        return True, stage_id or "central_artifact"
    return False, stage_id or "unknown"


def _fetch_project_items(db_path: Path) -> List[dict]:
    """Lê itens da tabela `items` suportando schemas antigos e recentes."""
    with open_sqlite_readonly(db_path) as conn:
        cols = get_table_columns(conn, "items")
        if not cols or "file_hash" not in cols:
            return []

        wanted = [
            "original_path",
            "staging_path",
            "status",
            "file_size_bytes",
            "file_hash",
            "category",
            "relative_dest_dir",
            "target_filename",
        ]
        select_exprs = [col if col in cols else f"'' AS {col}" for col in wanted]
        conn.row_factory = sqlite3.Row
        rows = conn.execute(f"SELECT {', '.join(select_exprs)} FROM items").fetchall()
        return [dict(r) for r in rows]


def run_audit(
    projects_dir: Path,
    new_project: str,
    old_project: str,
) -> AuditResult:
    """Executa a auditoria completa somente-leitura nos bancos SQLite do IRIS."""
    central_db = projects_dir / "iris_central.db"
    new_db = projects_dir / f"{new_project}.db"
    old_db = projects_dir / f"{old_project}.db"

    if not new_db.exists():
        raise FileNotFoundError(f"Banco do projeto novo não encontrado: {new_db}")
    if not old_db.exists():
        raise FileNotFoundError(f"Banco do projeto antigo não encontrado: {old_db}")

    projects_meta, central_artifact_projects = load_central_metadata(central_db)
    new_source = str(projects_meta.get(new_project, {}).get("source_path") or "")
    old_source = str(projects_meta.get(old_project, {}).get("source_path") or "")

    new_rows = _fetch_project_items(new_db)
    old_rows = _fetch_project_items(old_db)

    # 1. Comparação Projeto Novo vs Projeto Antigo
    new_hs = Counter((r["file_hash"], int(r["file_size_bytes"] or 0)) for r in new_rows)
    old_hs = Counter((r["file_hash"], int(r["file_size_bytes"] or 0)) for r in old_rows)
    missing_multiset = new_hs - old_hs
    covered_count = len(new_rows) - sum(missing_multiset.values())

    old_by_rel: Dict[str, dict] = {}
    old_by_hash: Dict[str, List[dict]] = defaultdict(list)
    old_target_names_by_hash: Dict[str, Set[str]] = defaultdict(set)

    for r in old_rows:
        h = str(r["file_hash"] or "")
        if h:
            old_by_hash[h].append(r)
            tname = str(r["target_filename"] or "").strip()
            if _is_iris_renamed_target(tname):
                old_target_names_by_hash[h].add(tname.lower())
        rel = _strip_drive_or_root_prefix(str(r["original_path"] or ""), old_source).lower()
        if rel:
            old_by_rel[rel] = r

    new_hash_set = {str(r["file_hash"] or "") for r in new_rows if r["file_hash"]}
    old_extra_recycle = 0
    old_extra_other = 0
    for r in old_rows:
        if str(r["file_hash"] or "") not in new_hash_set:
            if "$recycle.bin" in str(r["original_path"] or "").lower():
                old_extra_recycle += 1
            else:
                old_extra_other += 1

    # Coleta também target_filenames gerados por projetos intermediários em `organize`
    # (ex.: HD_EXTERNO_PROCESSAR) para manter linhagem se houve re-ingestão pós-EXIF.
    lineage_names_by_hash: Dict[str, Set[str]] = defaultdict(
        set, {k: set(v) for k, v in old_target_names_by_hash.items()}
    )

    # 2. Varrer todos os demais bancos de projetos
    hash_to_final_projects: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    hash_to_organize_projects: Dict[str, List[str]] = defaultdict(list)
    lineage_name_to_final_projects: Dict[str, List[Tuple[str, str]]] = defaultdict(list)

    all_dbs = sorted(projects_dir.glob("*.db"))
    # Primeiro passo: coletar lineage target_filenames de projetos em organize
    # e matches diretos de hash em todos os projetos
    post_organize_dbs: List[Tuple[str, str, Path]] = []

    for db_path in all_dbs:
        if db_path.name in ("iris_central.db", f"{new_project}.db"):
            continue
        proj_name = db_path.stem
        is_final, stage_id = is_final_processed_project(
            proj_name, projects_meta, central_artifact_projects
        )
        if is_final:
            post_organize_dbs.append((proj_name, stage_id, db_path))
            continue

        # Projeto pré-final (ex: old_project ou HD_EXTERNO_PROCESSAR)
        if proj_name == old_project:
            for h in old_by_hash:
                if h in new_hash_set:
                    hash_to_organize_projects[h].append(proj_name)
            continue

        rows = _fetch_project_items(db_path)
        if not rows:
            continue
        seen_hashes: Set[str] = set()
        for r in rows:
            h = str(r["file_hash"] or "")
            if h in new_hash_set:
                seen_hashes.add(h)
                tname = str(r["target_filename"] or "").strip()
                if _is_iris_renamed_target(tname):
                    lineage_names_by_hash[h].add(tname.lower())
        for h in seen_hashes:
            hash_to_organize_projects[h].append(proj_name)

    # Índice reverso de nomes de linhagem conhecidos para os hashes do projeto novo
    target_name_to_hashes: Dict[str, Set[str]] = defaultdict(set)
    for h, names in lineage_names_by_hash.items():
        for name in names:
            target_name_to_hashes[name].add(h)

    # Segundo passo: varrer todos os projetos finais (pós-organize)
    for proj_name, stage_id, db_path in post_organize_dbs:
        rows = _fetch_project_items(db_path)
        if not rows:
            continue
        matched_hashes_here: Set[str] = set()
        matched_names_here: Set[str] = set()

        for r in rows:
            h = str(r["file_hash"] or "")
            if h and h in new_hash_set:
                matched_hashes_here.add(h)

            orig_name = Path(str(r["original_path"] or "").replace("\\", "/")).name.lower()
            if orig_name in target_name_to_hashes:
                matched_names_here.add(orig_name)

            targ_name = str(r["target_filename"] or "").strip().lower()
            if targ_name in target_name_to_hashes:
                matched_names_here.add(targ_name)

        for h in matched_hashes_here:
            hash_to_final_projects[h].append((proj_name, stage_id))
        for name in matched_names_here:
            lineage_name_to_final_projects[name].append((proj_name, stage_id))

    # 3. Classificar cada item do projeto novo
    audited_items: List[AuditedItem] = []
    exact_rel_matches = 0
    final_project_hits: Counter = Counter()

    for r in new_rows:
        orig_path = str(r["original_path"] or "")
        staging_path = str(r["staging_path"] or "")
        size_bytes = int(r["file_size_bytes"] or 0)
        h = str(r["file_hash"] or "")
        rel_new = _strip_drive_or_root_prefix(orig_path, new_source)
        rel_from_raw = _extract_raw_relative_path(staging_path)

        old_rec = old_by_rel.get(rel_new.lower())
        old_rel_ok = False
        if old_rec and str(old_rec["file_hash"] or "") == h and int(old_rec["file_size_bytes"] or 0) == size_bytes:
            old_rel_ok = True
            exact_rel_matches += 1
        elif h in old_by_hash:
            old_rec = old_by_hash[h][0]

        matched_old = old_rec is not None or (h in old_by_hash)
        old_cat = str(old_rec["category"] or "") if old_rec else ""
        old_dest = str(old_rec["relative_dest_dir"] or "") if old_rec else ""
        old_tname = str(old_rec["target_filename"] or "") if old_rec else ""

        final_hits = list(hash_to_final_projects.get(h, []))
        match_type = "hash_exact" if final_hits else "none"

        if not final_hits:
            lineage_hits: List[Tuple[str, str]] = []
            seen_p: Set[str] = set()
            for tname in lineage_names_by_hash.get(h, set()):
                for p_name, st_id in lineage_name_to_final_projects.get(tname, []):
                    if p_name not in seen_p:
                        seen_p.add(p_name)
                        lineage_hits.append((p_name, st_id))
            if lineage_hits:
                final_hits = lineage_hits
                match_type = "filename_lineage"

        if final_hits:
            status_group = "ja_processados"
            for p_name, _ in final_hits:
                final_project_hits[p_name] += 1
        else:
            status_group = "nao_processados"

        audited_items.append(
            AuditedItem(
                original_path=orig_path,
                staging_path=staging_path,
                file_size_bytes=size_bytes,
                file_hash=h,
                relative_path=rel_from_raw,
                matched_in_old=matched_old,
                old_relative_match=old_rel_ok,
                old_category=old_cat,
                old_dest_dir=old_dest,
                old_target_filename=old_tname,
                status_group=status_group,
                match_type=match_type,
                final_projects=[p for p, _ in final_hits],
                final_stages=[s for _, s in final_hits],
                organize_only_projects=list(hash_to_organize_projects.get(h, [])),
            )
        )

    proc_items = [it for it in audited_items if it.status_group == "ja_processados"]
    unproc_items = [it for it in audited_items if it.status_group == "nao_processados"]

    return AuditResult(
        new_project=new_project,
        old_project=old_project,
        new_total_items=len(new_rows),
        new_distinct_hashes=len(new_hash_set),
        old_total_items=len(old_rows),
        old_distinct_hashes=len({str(r["file_hash"] or "") for r in old_rows if r["file_hash"]}),
        exact_hash_size_covered_count=covered_count,
        exact_relpath_match_count=exact_rel_matches,
        old_extra_recycle_bin_count=old_extra_recycle,
        old_extra_other_count=old_extra_other,
        items=audited_items,
        processed_count=len(proc_items),
        unprocessed_count=len(unproc_items),
        processed_distinct_hashes=len({it.file_hash for it in proc_items}),
        unprocessed_distinct_hashes=len({it.file_hash for it in unproc_items}),
        final_project_hits=dict(final_project_hits.most_common()),
    )


def export_reports(result: AuditResult, output_dir: Path) -> Tuple[Path, Path, Path]:
    """Exporta `audit_summary.md`, `ja_processados.csv` e `nao_processados.csv`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / "audit_summary.md"
    proc_csv_path = output_dir / "ja_processados.csv"
    unproc_csv_path = output_dir / "nao_processados.csv"

    csv_headers = [
        "status_group",
        "match_type",
        "file_hash",
        "file_size_bytes",
        "relative_path",
        "staging_path",
        "original_path",
        "old_category",
        "old_dest_dir",
        "old_target_filename",
        "final_projects",
        "final_stages",
        "organize_only_projects",
    ]

    with open(proc_csv_path, "w", newline="", encoding="utf-8-sig") as f_proc, open(
        unproc_csv_path, "w", newline="", encoding="utf-8-sig"
    ) as f_unproc:
        w_proc = csv.writer(f_proc)
        w_unproc = csv.writer(f_unproc)
        w_proc.writerow(csv_headers)
        w_unproc.writerow(csv_headers)

        for it in result.items:
            row = [
                it.status_group,
                it.match_type,
                it.file_hash,
                it.file_size_bytes,
                it.relative_path,
                it.staging_path,
                it.original_path,
                it.old_category,
                it.old_dest_dir,
                it.old_target_filename,
                "; ".join(it.final_projects),
                "; ".join(it.final_stages),
                "; ".join(it.organize_only_projects),
            ]
            if it.status_group == "ja_processados":
                w_proc.writerow(row)
            else:
                w_unproc.writerow(row)

    # Breakdown por pasta raiz em G:\1
    folder_stats: Dict[str, Dict[str, int]] = defaultdict(lambda: {"proc": 0, "unproc": 0, "bytes_proc": 0, "bytes_unproc": 0})
    for it in result.items:
        top = Path(it.relative_path).parts[0] if Path(it.relative_path).parts else "(raiz)"
        if it.status_group == "ja_processados":
            folder_stats[top]["proc"] += 1
            folder_stats[top]["bytes_proc"] += it.file_size_bytes
        else:
            folder_stats[top]["unproc"] += 1
            folder_stats[top]["bytes_unproc"] += it.file_size_bytes

    lines = [
        f"# Auditoria de Sobreposição e Processamento: `{result.new_project}` vs `{result.old_project}`",
        "",
        "## Resumo Comparativo",
        f"- **Projeto Novo:** `{result.new_project}` — **{result.new_total_items}** arquivos (**{result.new_distinct_hashes}** hashes únicos)",
        f"- **Projeto Antigo:** `{result.old_project}` — **{result.old_total_items}** arquivos (**{result.old_distinct_hashes}** hashes únicos)",
        f"- **Cobertura Hash + Tamanho:** **{result.exact_hash_size_covered_count} / {result.new_total_items}** arquivos do projeto novo presentes no projeto antigo",
        f"- **Caminho Relativo + Hash Exato:** **{result.exact_relpath_match_count} / {result.new_total_items}**",
        f"- **Extras no Projeto Antigo:** `{result.old_extra_recycle_bin_count}` em `$RECYCLE.BIN`, `{result.old_extra_other_count}` outros",
        "",
        "## Separação: Já Processados vs. Ainda Não Processados",
        f"- **Já Processados (projetos pós-`organize`):** **{result.processed_count}** arquivos (**{result.processed_distinct_hashes}** hashes únicos)",
        f"- **Ainda Não Processados (somente até `organize`):** **{result.unprocessed_count}** arquivos (**{result.unprocessed_distinct_hashes}** hashes únicos)",
        "",
        "## Breakdown por Pasta de Origem",
        "| Pasta | Já Processados | Não Processados | GB Processados | GB Não Processados |",
        "|---|---:|---:|---:|---:|",
    ]

    for folder, st in sorted(folder_stats.items()):
        lines.append(
            f"| `{folder}` | {st['proc']} | {st['unproc']} | "
            f"{st['bytes_proc'] / (1024**3):.2f} | {st['bytes_unproc'] / (1024**3):.2f} |"
        )

    lines.extend(["", "## Top Projetos Finais Encontrados", "| Projeto | Arquivos Correspondentes |", "|---|---:|"])
    for proj_name, cnt in list(result.final_project_hits.items())[:30]:
        lines.append(f"| `{proj_name}` | {cnt} |")

    summary_path.write_text("\n".join(lines), encoding="utf-8")
    return summary_path, proc_csv_path, unproc_csv_path


def _resolve_non_colliding_dest(dest_path: Path, expected_size: int) -> Path:
    """Resolve colisão de destino preservando arquivos se houver conflito."""
    if not dest_path.exists():
        return dest_path
    stem = dest_path.stem
    suffix = dest_path.suffix
    parent = dest_path.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def separate_files_to_subfolders(
    result: AuditResult,
    base_dir: Path,
    raw_dir: Optional[Path] = None,
) -> Dict[str, int]:
    """
    Move fisicamente os arquivos de `raw/` para `base_dir/ja_processados/` e
    `base_dir/nao_processados/`, preservando o caminho relativo original.
    """
    proc_root = base_dir / "ja_processados"
    unproc_root = base_dir / "nao_processados"
    proc_root.mkdir(parents=True, exist_ok=True)
    unproc_root.mkdir(parents=True, exist_ok=True)

    stats = {
        "moved_processed": 0,
        "moved_unprocessed": 0,
        "already_in_destination": 0,
        "missing_source": 0,
        "errors": 0,
    }

    for it in result.items:
        src = Path(it.staging_path)
        target_root = proc_root if it.status_group == "ja_processados" else unproc_root
        rel = Path(it.relative_path) if it.relative_path else Path(src.name)
        dest = target_root / rel

        if not src.exists():
            if dest.exists() and dest.stat().st_size == it.file_size_bytes:
                stats["already_in_destination"] += 1
            else:
                stats["missing_source"] += 1
            continue

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            final_dest = _resolve_non_colliding_dest(dest, it.file_size_bytes)
            try:
                os.replace(str(src), str(final_dest))
            except OSError:
                shutil.move(str(src), str(final_dest))

            if not (final_dest.exists() and final_dest.stat().st_size == it.file_size_bytes):
                stats["errors"] += 1
                continue

            if it.status_group == "ja_processados":
                stats["moved_processed"] += 1
            else:
                stats["moved_unprocessed"] += 1
        except Exception as exc:
            console.print(f"[red]Erro ao mover {src}: {exc}[/red]")
            stats["errors"] += 1

    if raw_dir and raw_dir.exists():
        clean_empty_directories(raw_dir)

    return stats


def _render_console_summary(result: AuditResult) -> None:
    """Exibe resumo tabular no console via Rich."""
    console.print(
        Panel.fit(
            f"[bold cyan]IRIS - Auditoria de Sobreposição e Linhagem[/bold cyan]\n"
            f"Projeto Novo: [yellow]{result.new_project}[/yellow] ({result.new_total_items} itens)\n"
            f"Projeto Base: [yellow]{result.old_project}[/yellow] ({result.old_total_items} itens)",
            border_style="cyan",
        )
    )

    table = Table(title="Resultado da Auditoria", show_header=True, header_style="bold magenta")
    table.add_column("Métrica", style="cyan")
    table.add_column("Arquivos", justify="right", style="green")
    table.add_column("Hashes Únicos", justify="right", style="yellow")

    table.add_row("Cobertura no projeto base (hash+tamanho)", str(result.exact_hash_size_covered_count), "-")
    table.add_row("Match exato caminho relativo + hash", str(result.exact_relpath_match_count), "-")
    table.add_row("Já processados (pós-organize)", str(result.processed_count), str(result.processed_distinct_hashes))
    table.add_row("Ainda não processados (só até organize)", str(result.unprocessed_count), str(result.unprocessed_distinct_hashes))
    console.print(table)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Audita sobreposição e linhagem entre projetos IRIS.")
    parser.add_argument("--new-project", required=True, help="Nome do projeto novo (ex: 2026-12-17_10-40_1)")
    parser.add_argument("--old-project", required=True, help="Nome do projeto base antigo (ex: 2026-11-10_22-57_F)")
    parser.add_argument(
        "--projects-dir",
        type=Path,
        default=Path.home() / ".iris" / "projects",
        help="Diretório dos bancos SQLite dos projetos (padrão: ~/.iris/projects)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Diretório para salvar os relatórios e subpastas separadas (padrão: pai da pasta raw)",
    )
    parser.add_argument(
        "--apply-separation",
        action="store_true",
        help="Move fisicamente os arquivos de raw/ para ja_processados/ e nao_processados/",
    )

    args = parser.parse_args(argv)
    result = run_audit(args.projects_dir, args.new_project, args.old_project)
    _render_console_summary(result)

    raw_dir = _detect_raw_dir(result.items, args.new_project)
    out_dir = args.output_dir or (raw_dir.parent if raw_dir else Path(f"C:/IRIS/1_Entrada/{args.new_project}"))
    summary_path, proc_csv, unproc_csv = export_reports(result, out_dir)
    console.print(f"[green]Relatórios gerados em:[/green] {out_dir}")
    console.print(f"  - {summary_path.name}")
    console.print(f"  - {proc_csv.name}")
    console.print(f"  - {unproc_csv.name}")

    if args.apply_separation:
        console.print("[yellow]Aplicando separação física em subpastas...[/yellow]")
        move_stats = separate_files_to_subfolders(result, out_dir, raw_dir=raw_dir)
        console.print(f"[bold green]Separação concluída:[/bold green] {move_stats}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
