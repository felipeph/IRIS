from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime
import statistics
import re

from src.core.metadata import MediaMetadata, parse_shutter_seconds
from src.core.namer import generate_target_filename

@dataclass
class ClassifiedItem:
    metadata: MediaMetadata
    category: str  # "astro_lua", "timelapse", "timelapse_long_exposure", "video", "rajada", "avulsa"
    relative_dest_dir: Path
    target_filename: str
    extra_dest_dirs: list[Path] = field(default_factory=list)
    burst_id: str = ""

@dataclass(frozen=True)
class TimelapseProfile:
    name: str                      # "normal" | "long_exposure"
    category: str                  # "timelapse" | "timelapse_long_exposure"
    root_dir: str                  # "4_Timelapses" | "4_Timelapses_LongaExposicao"
    min_photos: int
    min_interval: float            # cadência mínima aceita (s)
    max_interval: float            # cadência máxima aceita (s)
    tolerance_ratio: float         # ex: 0.25 = ±25% da cadência
    tolerance_min_seconds: float   # piso absoluto da tolerância
    stall_factor_max: float        # delta de travada <= factor * cadência
    max_stall_fraction: float      # % máx de deltas travados no segmento
    min_regular_fraction: float    # % mín de deltas dentro da tolerância
    min_shutter: float | None      # None = sem filtro; senão exige shutter >= valor
    max_shutter: float | None      # normal: shutter < min_shutter da longa exposição

    def eligible(self, shutter: float) -> bool:
        if self.min_shutter is not None and shutter < self.min_shutter:
            return False
        if self.max_shutter is not None and shutter >= self.max_shutter:
            return False
        return True

@dataclass(frozen=True)
class TimelapseSegment:
    start: int
    end: int
    profile: TimelapseProfile

    def __iter__(self):
        yield self.start
        yield self.end

    def __getitem__(self, item):
        if item == 0:
            return self.start
        elif item == 1:
            return self.end
        raise IndexError("TimelapseSegment index out of range")

def load_profiles(cfg: dict | None = None) -> tuple[TimelapseProfile, TimelapseProfile, bool]:
    if cfg is None:
        cfg = {}
    n = cfg.get("timelapse_normal", {})
    le = cfg.get("timelapse_long_exposure", {})
    legacy_astro = cfg.get("astro_timelapse", {})

    le_min_shutter = float(le.get("min_shutter_seconds", legacy_astro.get("min_shutter_seconds", 5.0)))
    le_enabled = bool(le.get("enabled", True))

    normal_min_photos = int(n.get("min_photos", cfg.get("timelapse_min_photos", 200)))
    normal_max_interval = float(n.get("max_interval_seconds", cfg.get("timelapse_max_interval_seconds", 60.0)))
    normal_tol = float(n.get("tolerance_ratio", cfg.get("timelapse_tolerance_ratio", 0.25)))

    normal = TimelapseProfile(
        name="normal",
        category="timelapse",
        root_dir="4_Timelapses",
        min_photos=normal_min_photos,
        min_interval=float(n.get("min_interval_seconds", 0.3)),
        max_interval=normal_max_interval,
        tolerance_ratio=normal_tol,
        tolerance_min_seconds=float(n.get("tolerance_min_seconds", 0.5)),
        stall_factor_max=float(n.get("stall_factor_max", 4.0)),
        max_stall_fraction=float(n.get("max_stall_fraction", 0.05)),
        min_regular_fraction=float(n.get("min_regular_fraction", 0.90)),
        min_shutter=None,
        max_shutter=le_min_shutter,
    )

    le_min_photos = int(le.get("min_photos", 60))
    le_max_interval = float(le.get("max_interval_seconds", legacy_astro.get("max_interval_seconds", 180.0)))
    le_tol = float(le.get("tolerance_ratio", 0.15))

    long_exp = TimelapseProfile(
        name="long_exposure",
        category="timelapse_long_exposure",
        root_dir=str(le.get("folder", "4_Timelapses_LongaExposicao")),
        min_photos=le_min_photos,
        min_interval=le_min_shutter,
        max_interval=le_max_interval,
        tolerance_ratio=le_tol,
        tolerance_min_seconds=float(le.get("tolerance_min_seconds", 3.0)),
        stall_factor_max=float(le.get("stall_factor_max", 5.0)),
        max_stall_fraction=float(le.get("max_stall_fraction", 0.15)),
        min_regular_fraction=float(le.get("min_regular_fraction", 0.85)),
        min_shutter=le_min_shutter,
        max_shutter=None,
    )

    return normal, long_exp, le_enabled

IRIS_TIMELAPSE_AUTO_PATTERN = re.compile(r"^timelapse_\d{2}-\d{2}-\d{2}$", re.IGNORECASE)

def is_timelapse_folder_name(folder_name: str) -> bool:
    """Verifica se o nome de uma pasta indica explicitamente ser um timelapse manual do usuário."""
    if not folder_name:
        return False
    folder_str = str(folder_name).strip()
    if IRIS_TIMELAPSE_AUTO_PATTERN.match(folder_str):
        return False
    clean = folder_str.lower().replace("_", " ").replace("-", " ")
    return "timelapse" in clean or "time lapse" in clean

def _is_quantized_cadence_window(window: list[float], profile: TimelapseProfile) -> tuple[bool, int]:
    """
    Verifica se a janela corresponde a uma cadência quantizada em segundos inteiros
    pelo relógio da câmera (ex: 0.5s gerando deltas 0s e 1s, ou 1.75s gerando deltas 1s e 2s,
    ou 2.5s gerando deltas 2s e 3s).
    Retorna (is_quantized, k) onde os deltas regulares esperados são k e k+1.
    """
    if not window:
        return False, 0
    if any(d < 0.0 for d in window):
        return False, 0
    mean_d = sum(window) / len(window)
    # Aplica-se a cadências onde o jitter de quantização de segundo inteiro afeta a tolerância (mean_d <= 4.0s)
    if not (profile.min_interval <= mean_d <= min(4.0, profile.max_interval)):
        return False, 0
    k = int(mean_d)
    allowed = {float(k), float(k + 1)}

    match_count = sum(1 for d in window if d in allowed)
    if match_count < int(len(window) * 0.75):
        return False, 0
    return True, k

def _is_fast_cadence_window(window: list[float], profile: TimelapseProfile) -> bool:
    """Compatibilidade retroativa: checa se janela é cadência rápida subsegundo."""
    is_quant, k = _is_quantized_cadence_window(window, profile)
    return is_quant and k == 0

def _is_isolated_stall(deltas: list[float], j: int, anchor: float, tol: float, profile: TimelapseProfile) -> bool:
    d = deltas[j]
    if d <= anchor + tol or d > anchor * profile.stall_factor_max:
        return False
    # Travada isolada de buffer / frame pulado: o delta seguinte retorna à cadência
    if j + 1 < len(deltas):
        nxt = deltas[j + 1]
        return abs(nxt - anchor) <= tol
    return False

def _validate_segment(n_photos: int, ok_deltas: list[float], stalls: int, profile: TimelapseProfile) -> bool:
    if n_photos < profile.min_photos:
        return False
    total_deltas = n_photos - 1
    if total_deltas <= 0:
        return False

    reg_fraction = len(ok_deltas) / total_deltas
    if reg_fraction < profile.min_regular_fraction:
        return False

    stall_fraction = stalls / total_deltas
    if stall_fraction > profile.max_stall_fraction:
        return False

    if len(ok_deltas) >= 2:
        mean_d = statistics.mean(ok_deltas)
        if mean_d > 0:
            stdev_d = statistics.stdev(ok_deltas)
            cv = stdev_d / mean_d
            max_cv = 0.20 if profile.name == "normal" else 0.25
            if cv > max_cv:
                return False

    return True

def _has_quantized_recovery(deltas: list[float], j: int, allowed: set[float], stall_max: float) -> bool:
    """Verifica se o delta após `j` retorna à cadência regular em até 2 passos."""
    n_deltas = len(deltas)
    if j + 1 >= n_deltas or deltas[j + 1] in allowed:
        return True
    return j + 2 < n_deltas and deltas[j + 1] <= stall_max and deltas[j + 2] in allowed


def _is_paired_subsecond_jitter(
    deltas: list[float],
    shutters: list[float],
    profile: TimelapseProfile,
    skip: set[int],
    i: int,
    j: int,
) -> bool:
    """Reconhece delta 2.0s em k=0 quando compensado por 0.0s adjacente (média 1s/foto)."""
    if deltas[j] != 2.0:
        return False
    if j > i and deltas[j - 1] == 0.0:
        return True
    next_idx = j + 2
    return (
        j + 1 < len(deltas)
        and deltas[j + 1] == 0.0
        and next_idx < len(shutters)
        and next_idx not in skip
        and profile.eligible(shutters[next_idx])
    )


def _try_adapt_quantized_regime(
    deltas: list[float],
    shutters: list[float],
    profile: TimelapseProfile,
    skip: set[int],
    j: int,
    win_size: int,
    current_k: int,
    initial_k: int,
    initial_mean: float,
) -> tuple[int, set[float], float] | None:
    """Verifica se a janela à frente mudou suavemente para um regime quantizado vizinho."""
    n_deltas = len(deltas)
    if (n_deltas - j) < 4:
        return None
    next_win = deltas[j : min(n_deltas, j + win_size)]
    win_end_photo = min(len(shutters) - 1, j + len(next_win))
    if any(idx in skip or not profile.eligible(shutters[idx]) for idx in range(j, win_end_photo + 1)):
        return None
    is_q_new, k_new = _is_quantized_cadence_window(next_win, profile)
    if not is_q_new or k_new == current_k or abs(k_new - initial_k) > 1:
        return None
    new_mean = sum(next_win) / len(next_win)
    if abs(new_mean - initial_mean) > max(0.75, initial_mean * 0.4):
        return None
    new_allowed = {float(k_new), float(k_new + 1)}
    new_stall_max = max(float(k_new + 2), float(k_new + 1) * profile.stall_factor_max)
    return k_new, new_allowed, new_stall_max


def _segment_cadence_seconds(photos: list[MediaMetadata], seg: TimelapseSegment) -> float:
    """Calcula a cadência média (s/foto) de um segmento de timelapse."""
    span = max(1, seg.end - seg.start)
    return max(0.0, (photos[seg.end].timestamp - photos[seg.start].timestamp).total_seconds() / span)


def _merge_adjacent_segments(
    segments: list[TimelapseSegment],
    photos: list[MediaMetadata],
    shutters: list[float],
    profile: TimelapseProfile,
    skip: set[int],
) -> list[TimelapseSegment]:
    """Une segmentos adjacentes do mesmo perfil e cadência compatível separados por breve jitter/stall."""
    if len(segments) <= 1:
        return segments

    merged: list[TimelapseSegment] = [segments[0]]
    for curr in segments[1:]:
        prev = merged[-1]
        gap_photos = curr.start - prev.end - 1
        if 0 <= gap_photos <= 3:
            crosses_ineligible = any(
                idx in skip or not profile.eligible(shutters[idx])
                for idx in range(prev.end + 1, curr.start)
            )
            if not crosses_ineligible:
                gap_seconds = (photos[curr.start].timestamp - photos[prev.end].timestamp).total_seconds()
                cad_prev = _segment_cadence_seconds(photos, prev)
                cad_curr = _segment_cadence_seconds(photos, curr)
                cadences_compatible = abs(cad_prev - cad_curr) <= max(1.0, min(cad_prev, cad_curr) * 0.5)
                max_gap_seconds = max(10.0, max(cad_prev, cad_curr) * profile.stall_factor_max)
                if cadences_compatible and 0.0 <= gap_seconds <= max_gap_seconds:
                    merged[-1] = TimelapseSegment(prev.start, curr.end, prev.profile)
                    continue
        merged.append(curr)
    return merged


def _scan_segments(
    photos: list[MediaMetadata],
    shutters: list[float],
    profile: TimelapseProfile,
    skip: set[int]
) -> list[TimelapseSegment]:
    if len(photos) < profile.min_photos:
        return []

    deltas = [
        (photos[k].timestamp - photos[k - 1].timestamp).total_seconds()
        for k in range(1, len(photos))
    ]
    n_deltas = len(deltas)
    segments: list[TimelapseSegment] = []
    i = 0
    W = 8

    while i < n_deltas:
        if i in skip or not profile.eligible(shutters[i]):
            i += 1
            continue

        if (len(photos) - i) < profile.min_photos:
            break

        win_size = min(W, n_deltas - i)
        if win_size < 4:
            break

        window = deltas[i : i + win_size]
        eligible_window = True
        for idx in range(i, i + win_size + 1):
            if idx in skip or not profile.eligible(shutters[idx]):
                eligible_window = False
                break
        if not eligible_window:
            i += 1
            continue

        # Caso A: Cadência Quantizada em segundos inteiros (ex: 0s/1s, 1s/2s, 2s/3s)
        is_quant, k = _is_quantized_cadence_window(window, profile) if profile.name == "normal" else (False, 0)
        if is_quant:
            initial_k = k
            max_k = k
            initial_mean = sum(window) / len(window)
            allowed = {float(k), float(k + 1)}
            stall_max = max(float(k + 2), float(k + 1) * profile.stall_factor_max)
            j = i
            ok_deltas = []
            stalls = 0
            while j < n_deltas:
                next_photo_idx = j + 1
                if next_photo_idx in skip or not profile.eligible(shutters[next_photo_idx]):
                    break
                d = deltas[j]
                if d in allowed:
                    ok_deltas.append(d)
                    j += 1
                elif k >= 1 and d == 0.0 and _has_quantized_recovery(deltas, j, allowed, stall_max):
                    # Foto duplicada ou colisão no mesmo segundo em cadência >= 1s
                    ok_deltas.append(d)
                    j += 1
                elif k == 0 and _is_paired_subsecond_jitter(deltas, shutters, profile, skip, i, j):
                    # Jitter simétrico de quantização em cadência sub-segundo (par 2s+0s = 1s/foto)
                    ok_deltas.append(d)
                    j += 1
                else:
                    adapted = (
                        _try_adapt_quantized_regime(
                            deltas, shutters, profile, skip, j, W, k, initial_k, initial_mean
                        )
                        if d <= stall_max
                        else None
                    )
                    if adapted is not None:
                        k, allowed, stall_max = adapted
                        max_k = max(max_k, k)
                        continue
                    if float(k + 1) < d <= stall_max and _has_quantized_recovery(deltas, j, allowed, stall_max):
                        next_stalls = stalls + 1
                        if next_stalls > max(2, int(profile.max_stall_fraction * (j - i + 1))):
                            break
                        stalls = next_stalls
                        j += 1
                    else:
                        break
            
            n_photos = j - i + 1
            if n_photos >= profile.min_photos:
                total_deltas = n_photos - 1
                reg_fraction = len(ok_deltas) / total_deltas
                stall_fraction = stalls / total_deltas
                mean_d = sum(ok_deltas) / len(ok_deltas) if ok_deltas else 0.0
                
                max_bound = float(max_k + 1) if max_k > 0 else 1.0
                if (reg_fraction >= profile.min_regular_fraction and 
                    stall_fraction <= profile.max_stall_fraction and 
                    profile.min_interval <= mean_d <= max_bound):
                    segments.append(TimelapseSegment(i, j, profile))
                    i = j + 1
                    continue
            i += 1
            continue

        anchor = statistics.median(window)
        if not (profile.min_interval <= anchor <= profile.max_interval):
            i += 1
            continue

        if profile.name == "long_exposure" and anchor < shutters[i] * 0.9:
            i += 1
            continue

        tol = max(profile.tolerance_min_seconds, anchor * profile.tolerance_ratio)
        reg_count = sum(1 for d in window if abs(d - anchor) <= tol)
        if reg_count < int(win_size * 0.75):
            i += 1
            continue

        j = i
        ok_deltas = []
        stalls = 0
        regular_anchor = anchor

        while j < n_deltas:
            next_photo_idx = j + 1
            if next_photo_idx in skip or not profile.eligible(shutters[next_photo_idx]):
                break

            d = deltas[j]
            if abs(d - regular_anchor) <= tol:
                ok_deltas.append(d)
                if len(ok_deltas) >= 5:
                    cand = statistics.median(ok_deltas[-20:])
                    if abs(cand - anchor) <= anchor * 0.10:
                        regular_anchor = cand
                j += 1
            elif _is_isolated_stall(deltas, j, regular_anchor, tol, profile):
                next_stalls = stalls + 1
                if next_stalls > max(2, int(profile.max_stall_fraction * (j - i + 1))):
                    break
                stalls = next_stalls
                j += 1
            else:
                break

        n_photos = j - i + 1
        if _validate_segment(n_photos, ok_deltas, stalls, profile):
            segments.append(TimelapseSegment(i, j, profile))
            i = j + 1
        else:
            i += 1

    return _merge_adjacent_segments(segments, photos, shutters, profile, skip)

def find_timelapse_segments(photos: list[MediaMetadata], config: dict | None = None) -> list[TimelapseSegment]:
    """
    Identifica segmentos contíguos de fotos da mesma câmera que formam timelapses.
    Separa a detecção em dois perfis independentes:
    1. Longa Exposição (shutter >= min_shutter_seconds): astrofotografia, gaps harmônicos de buffer.
    2. Normal (shutter < min_shutter_seconds): fotos diurnas/gerais com cadência estrita e anti-rajada.
    """
    if not photos or len(photos) < 2:
        return []

    if config is None:
        config = {}

    normal_prof, le_prof, le_enabled = load_profiles(config)
    shutters = [parse_shutter_seconds(p.shutter_str) or 0.0 for p in photos]

    segments: list[TimelapseSegment] = []
    used_photo_indices: set[int] = set()

    # 1. Escanear primeiro por Longa Exposição (mais restritivo / específico)
    if le_enabled:
        le_segments = _scan_segments(photos, shutters, le_prof, skip=set())
        for seg in le_segments:
            segments.append(seg)
            used_photo_indices.update(range(seg.start, seg.end + 1))

    # 2. Escanear em seguida por Normal (fotos gerais / diurnas), pulando fotos já usadas
    normal_segments = _scan_segments(photos, shutters, normal_prof, skip=used_photo_indices)
    segments.extend(normal_segments)

    segments.sort(key=lambda s: s.start)
    return segments

def _classify_bursts_and_singles(photos: list[MediaMetadata], class_config: dict, name_config: dict, classified: list[ClassifiedItem]):
    if not photos:
        return

    enable_burst = class_config.get("enable_burst_detection", True)
    burst_interval = class_config.get("burst_interval_seconds", 1.5)

    if not enable_burst:
        for it in photos:
            y, m, d = it.date_str.split("-")
            bdir = Path("2_AlbunsDatas") / y / m / d
            target_name = generate_target_filename(it, name_config)
            classified.append(ClassifiedItem(
                metadata=it,
                category="avulsa",
                relative_dest_dir=bdir,
                target_filename=target_name,
                burst_id="",
            ))
        return

    current_burst = [photos[0]]
    burst_groups = [current_burst]

    for prev, curr in zip(photos[:-1], photos[1:]):
        delta = (curr.timestamp - prev.timestamp).total_seconds()
        if prev.date_str == curr.date_str and 0.0 <= delta <= burst_interval:
            current_burst.append(curr)
        else:
            current_burst = [curr]
            burst_groups.append(current_burst)

    for group in burst_groups:
        first = group[0]
        y, m, d = first.date_str.split("-")
        if len(group) >= 2:
            burst_id = f"rajada_{first.date_str}_{first.time_str}"
            bdir = Path("2_AlbunsDatas") / y / m / d / f"rajada_{first.time_str}"
            cat = "rajada"
        else:
            burst_id = ""
            bdir = Path("2_AlbunsDatas") / y / m / d
            cat = "avulsa"

        for it in group:
            target_name = generate_target_filename(it, name_config)
            classified.append(ClassifiedItem(
                metadata=it,
                category=cat,
                relative_dest_dir=bdir,
                target_filename=target_name,
                burst_id=burst_id,
            ))

def _classify_timelapse(
    photos: list[MediaMetadata],
    name_config: dict,
    classified: list[ClassifiedItem],
    class_config: dict | None = None,
    profile: TimelapseProfile | None = None
):
    if not photos:
        return
    first = photos[0]
    parts = first.date_str.split("-")
    if len(parts) == 3:
        y, m, d = parts
    else:
        y, m, d = "SemData", "00", "00"

    root_dir = profile.root_dir if profile else "4_Timelapses"
    category = profile.category if profile else "timelapse"

    cam_folder = first.camera_make or "Camera"
    tl_dir = Path(root_dir) / cam_folder / y / m / d / f"timelapse_{first.time_str}"

    # Configuração de Amostragem para Álbuns (2_AlbunsDatas)
    enable_samples = True
    sample_interval_sec = 300.0  # 5 minutos padrão
    if class_config:
        enable_samples = class_config.get("enable_timelapse_album_samples", True)
        interval_min = class_config.get("timelapse_sample_interval_minutes", 5.0)
        try:
            sample_interval_sec = max(1.0, float(interval_min) * 60.0)
        except (ValueError, TypeError):
            sample_interval_sec = 300.0

    album_sample_dir = Path("2_AlbunsDatas") / y / m / d / f"timelapse_amostras_{first.time_str}"

    sampled_indices = set()
    if enable_samples and photos:
        # Primeiro frame garantido
        sampled_indices.add(0)
        last_sampled_dt = photos[0].timestamp

        # Intermediários espaçados por sample_interval_sec
        for idx in range(1, len(photos) - 1):
            curr_dt = photos[idx].timestamp
            if curr_dt and last_sampled_dt:
                delta = (curr_dt - last_sampled_dt).total_seconds()
                if delta >= sample_interval_sec:
                    sampled_indices.add(idx)
                    last_sampled_dt = curr_dt

        # Último frame garantido
        if len(photos) > 1:
            sampled_indices.add(len(photos) - 1)

    for idx, it in enumerate(photos):
        target_name = generate_target_filename(it, name_config)
        extra_dirs = [album_sample_dir] if idx in sampled_indices else []
        classified.append(ClassifiedItem(
            metadata=it,
            category=category,
            relative_dest_dir=tl_dir,
            target_filename=target_name,
            extra_dest_dirs=extra_dirs,
        ))

def classify_album_batch(items: list[MediaMetadata], name_config: dict, event_name: str) -> list[ClassifiedItem]:
    """Modo álbum: todas as mídias viram avulsas em 2_AlbunsDatas/<evento>/<YYYY>/<MM>/<DD>/ (sem timelapse/rajada/astro)."""
    from src.core.namer import sanitize_filename
    folder = sanitize_filename(event_name) or "Evento"
    base_dir = Path("2_AlbunsDatas") / folder
    classified: list[ClassifiedItem] = []
    for it in sorted(items, key=lambda x: x.timestamp):
        parts = (it.date_str or "").split("-")
        if len(parts) == 3 and all(parts):
            y, m, d = parts
        else:
            y, m, d = "SemData", "00", "00"
        bdir = base_dir / y / m / d
        classified.append(ClassifiedItem(
            metadata=it,
            category="album_video" if it.is_video else "avulsa",
            relative_dest_dir=bdir,
            target_filename=generate_target_filename(it, name_config),
            burst_id="",
        ))
    return classified


def classify_media_batch(items: list[MediaMetadata], class_config: dict | None = None, name_config: dict | None = None, album_mode: bool = False, event_name: str = "") -> list[ClassifiedItem]:
    if not items:
        return []

    if class_config is None:
        class_config = {}
    if name_config is None:
        name_config = {}

    if album_mode:
        return classify_album_batch(items, name_config, event_name)

    # Ordenar itens cronologicamente
    sorted_items = sorted(items, key=lambda x: x.timestamp)
    classified: list[ClassifiedItem] = []

    astro_items: list[MediaMetadata] = []
    video_items: list[MediaMetadata] = []
    general_photo_items: list[MediaMetadata] = []

    moon_zoom = float(class_config.get("moon_zoom_threshold_mm", 1000.0))
    for item in sorted_items:
        # 1. Astrofotografia (Lua RAW teleobjetiva extrema)
        is_moon_focal = item.focal_length_equiv is not None and item.focal_length_equiv >= moon_zoom
        if item.is_raw and is_moon_focal:
            astro_items.append(item)
        # 2. Vídeos
        elif item.is_video:
            video_items.append(item)
        # 3. Fotos Gerais (GoPro, Canon, Sony, smartphones, etc.)
        else:
            general_photo_items.append(item)

    # Processar itens de Astrofotografia (Lua) - Isolamento estrito por rajada
    if astro_items:
        astro_burst_interval = float(class_config.get("astro_burst_interval_seconds", 4.0))
        current_burst = [astro_items[0]]
        astro_bursts = [current_burst]
        for prev, curr in zip(astro_items[:-1], astro_items[1:]):
            delta = (curr.timestamp - prev.timestamp).total_seconds()
            if prev.date_str == curr.date_str and 0.0 <= delta <= astro_burst_interval:
                current_burst.append(curr)
            else:
                current_burst = [curr]
                astro_bursts.append(current_burst)

        for burst in astro_bursts:
            first = burst[0]
            y, m, d = first.date_str.split("-")
            session_dir = Path("5_Astrofotografia") / "Lua" / y / m / d / f"sessao_{first.time_str}"
            burst_id = f"rajada_{first.date_str}_{first.time_str}" if len(burst) >= 2 else ""
            for it in burst:
                target_name = generate_target_filename(it, name_config)
                classified.append(ClassifiedItem(
                    metadata=it,
                    category="astro_lua",
                    relative_dest_dir=session_dir,
                    target_filename=target_name,
                    burst_id=burst_id,
                ))

    # Processar Vídeos
    for it in video_items:
        y, m, d = it.date_str.split("-")
        vdir = Path("3_Videos") / y / m / d
        target_name = generate_target_filename(it, name_config)
        classified.append(ClassifiedItem(
            metadata=it,
            category="video",
            relative_dest_dir=vdir,
            target_filename=target_name,
        ))

    # Processar Fotos Gerais por Câmera / Fonte
    if general_photo_items:
        # Camada 1: Reconhecimento Estrutural por Pasta Pré-Organizada
        recognize_folders = class_config.get("recognize_timelapse_folders", True)
        min_folder_photos = class_config.get("timelapse_min_photos_folder", 30)

        remaining_general_photos: list[MediaMetadata] = []

        if recognize_folders:
            by_folder: dict[str, list[MediaMetadata]] = {}
            for item in general_photo_items:
                folder_name = getattr(item, "source_folder_name", "") or item.file_path.parent.name
                by_folder.setdefault(folder_name, []).append(item)

            for folder_name, f_photos in by_folder.items():
                if is_timelapse_folder_name(folder_name) and len(f_photos) >= min_folder_photos:
                    f_photos.sort(key=lambda x: (x.timestamp, x.original_stem))
                    shutters = [parse_shutter_seconds(p.shutter_str) or 0.0 for p in f_photos]
                    med_shutter = statistics.median(shutters) if shutters else 0.0
                    normal_prof, le_prof, le_enabled = load_profiles(class_config)
                    chosen_prof = le_prof if (le_enabled and med_shutter >= le_prof.min_shutter) else normal_prof
                    _classify_timelapse(f_photos, name_config, classified, class_config=class_config, profile=chosen_prof)
                else:
                    remaining_general_photos.extend(f_photos)
        else:
            remaining_general_photos = general_photo_items

        # Camada 2: Classificação Heurística por Câmera (para cartões SD / DCIM)
        if remaining_general_photos:
            by_camera: dict[tuple[str, str], list[MediaMetadata]] = {}
            for item in remaining_general_photos:
                cam_key = (item.camera_make or "Cam", item.camera_model or "Model")
                by_camera.setdefault(cam_key, []).append(item)

            for _, cam_photos in by_camera.items():
                cam_photos.sort(key=lambda x: (x.timestamp, x.original_stem))
                segments = find_timelapse_segments(cam_photos, class_config)

                if not segments:
                    _classify_bursts_and_singles(cam_photos, class_config, name_config, classified)
                else:
                    cur_idx = 0
                    for seg in segments:
                        start_idx = seg.start
                        end_idx = seg.end
                        if start_idx > cur_idx:
                            _classify_bursts_and_singles(cam_photos[cur_idx:start_idx], class_config, name_config, classified)
                        _classify_timelapse(
                            cam_photos[start_idx:end_idx + 1],
                            name_config,
                            classified,
                            class_config=class_config,
                            profile=seg.profile
                        )
                        cur_idx = end_idx + 1
                    if cur_idx < len(cam_photos):
                        _classify_bursts_and_singles(cam_photos[cur_idx:], class_config, name_config, classified)

    return classified
