# Plano 05 (P4) — Roadmap e Arquitetura das Novas Features (TODO.md)

## Goal Description
Especificar o design técnico e os contratos de implementação para os **3 itens pendentes** listados em [TODO.md](file:///c:/code/IRIS/TODO.md#L3-L6), estruturando cada evolução de forma desacoplada, aderente às invariantes do sistema e pronta para execução incremental.

---

## User Review Required

> [!IMPORTANT]
> **Features Pendentes no Roadmap:**
> As 3 features abaixo (`TIFFs empilhados`, `Scene Tags on-device` e `Thumbnails 4K`) podem ser implementadas em entregas independentes.

---

## Proposed Changes

### Feature 1 — Ingestão e Roteamento de TIFFs Empilhados Externos (`AstroSharpenStage`)

**Objetivo ([TODO.md](file:///c:/code/IRIS/TODO.md#L4)):**
Identificar TIFFs lunares já empilhados externamente (ex.: AutoStakkert, PSS manual), roteá-los via `OrganizeStage` para `8_Astro_Stack/Lua/YYYY/MM/DD/` e processá-los automaticamente no `AstroSharpenStage`.

#### [MODIFY] [classifier.py](file:///c:/code/IRIS/iris/src/core/classifier.py)
- Adicionar detecção no `classify_media_batch` antes do fallback para `general_photo_items`:
  - Critérios para classificar como `category="astro_stack_tiff"`:
    - Extensão `.tif` ou `.tiff` (`not item.is_raw` e `not item.is_video`), E
    - Nome do arquivo ou pasta de origem contém token indicador (`stack`, `pss`, `as!`, `autostakkert`, `astro_stack`, `lua`, `moon`), OU focal equivalente $\ge$ `moon_zoom_threshold_mm`.
  - Destino relativo: `Path("8_Astro_Stack") / "Lua" / y / m / d`.

#### [MODIFY] [stage.py](file:///c:/code/IRIS/iris/src/modules/astro_sharpen/stage.py)
- Além de ler `project.get_astro_stacks()`, consultar também `project.get_items(category="astro_stack_tiff")`, adicionando `Path(it.organized_path or it.staging_path)` à lista `stacks_to_process` (respeitando `project.is_astro_sharpen_done(...)`).

---

### Feature 2 — Inferência Local de Cena On-Device (Tags de Clima/Natureza)

**Objetivo ([TODO.md](file:///c:/code/IRIS/TODO.md#L5)):**
Extrair palavras-chave automáticas da cena (`nuvens`, `sol`, `chuva`, `por-do-sol`, `lua`, `neblina`, `floresta`) a partir de amostragem de frames em vídeos/timelapses localmente (sem custo de tokens ou APIs externas).

#### Design Proposto (Novo Módulo `src/modules/scene_tags/`)
- **[NEW] `iris/src/modules/scene_tags/analyzer.py`**:
  - Reutilizar `open_clip` (já listado em [requirements-bird.txt](file:///c:/code/IRIS/iris/requirements-bird.txt#L6)) ou modelo CLIP leve zero-shot em GPU/CPU com prompts fixos bilíngues mapeados para tags canônicas em PT-BR.
  - Amostrar até $N$ frames (ex.: 5 frames equidistantes de um timelapse ou vídeo) e agregar probabilidades acima de um limiar configurável (`min_scene_confidence: 0.25`).
- **Integração**:
  - Salvar `"scene_tags": [...]` dentro de `metadata_json` em `timelapses` e `edited_videos`.
  - Consumir `scene_tags` em [youtube/describers/timelapse.py](file:///c:/code/IRIS/iris/src/modules/youtube/describers/timelapse.py) e [video_edit.py](file:///c:/code/IRIS/iris/src/modules/youtube/describers/video_edit.py) para enriquecer tags e hashtags.
  - Fallback gracioso: se `open_clip` / `torch` não estiver disponível, o estágio/analisador apenas registra aviso e retorna `[]`.

---

### Feature 3 — Geração Automática de Thumbnails 4K para o YouTube

**Objetivo ([TODO.md](file:///c:/code/IRIS/TODO.md#L6)):**
Gerar thumbnails 16:9 de alta qualidade a partir do frame mais nítido do timelapse/vídeo com overlay discreto de metadados (data/hora, speedup/FPS, resolução e cidade/UF) e enviá-la ao YouTube após o upload.

#### Design Proposto (Novo Módulo `src/modules/youtube/thumbnail.py`)
- **[NEW] `iris/src/modules/youtube/thumbnail.py`**:
  - `select_sharpest_frame(video_path: Path, sample_count: int = 12) -> Image.Image`: usa `cv2.VideoCapture` + variância do Laplaciano para escolher o quadro mais nítido e livre de transição escura.
  - `render_thumbnail_with_overlay(frame_img: Image.Image, metadata: dict, output_path: Path) -> Path`: usa Pillow (`PIL.ImageDraw`, `PIL.ImageFont`) para desenhar uma faixa/badge discreta no canto inferior (respeitando margem de segurança 16:9 e limite de 2 MB da YouTube API para thumbnails).
- **[MODIFY] [stage.py](file:///c:/code/IRIS/iris/src/modules/youtube/stage.py)**:
  - Após `youtube.videos().insert(...)` retornar `video_id`, se `modules.youtube.auto_thumbnail` estiver ativo, chamar `youtube.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(thumb_path))).execute()`.

---

## Verification Plan

### Automated Tests
- **Feature 1**: Testes em `iris/tests/test_classifier.py` e `iris/tests/test_astro_wavelets.py` validando roteamento de `.tif` empilhado para `8_Astro_Stack` e encadeamento com `AstroSharpenStage`.
- **Feature 2**: Testes com mock do modelo CLIP validando agregação de `scene_tags` e fallback sem GPU/PyTorch.
- **Feature 3**: Testes em `iris/tests/test_timelapse_and_youtube.py` validando geração da imagem `.jpg` $\le 2\text{MB}$ via Pillow e chamada mockada a `youtube.thumbnails().set(...)`.

```powershell
python -m pytest iris/tests -v
```
