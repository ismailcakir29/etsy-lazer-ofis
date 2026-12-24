import hmac
import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
import xml.etree.ElementTree as ET

import ezdxf
import streamlit as st
import vtracer
from dotenv import load_dotenv, set_key
from PIL import Image, ImageOps
from svgpathtools import Line as SvgLine
from svgpathtools import parse_path as parse_svg_path

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:
    pass

# ==============================================================================
# Sabitler ve Proje Yolları
# ==============================================================================
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_ROOT = BASE_DIR / "siparisler"
ENV_PATH = BASE_DIR / ".env"

if ENV_PATH.is_file():
    load_dotenv(ENV_PATH)

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

DRAWABLE_TAGS = {
    "path",
    "rect",
    "circle",
    "ellipse",
    "polygon",
    "polyline",
    "line",
}

STROKE_KEYS = {
    "stroke",
    "stroke-width",
    "stroke-opacity",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-miterlimit",
    "stroke-dasharray",
    "stroke-dashoffset",
}

TURKISH_CHAR_MAP = str.maketrans(
    {
        "ç": "c",
        "Ç": "C",
        "ğ": "g",
        "Ğ": "G",
        "ı": "i",
        "İ": "I",
        "ö": "o",
        "Ö": "O",
        "ş": "s",
        "Ş": "S",
        "ü": "u",
        "Ü": "U",
    }
)

DEFAULT_GEMINI_MODELS = [
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-image-preview",
    "gemini-2.0-flash-exp-image-generation",
]


@dataclass
class CleanStats:
    kept_paths: int
    removed_white: int
    removed_strokes_or_empty: int
    paths_before_weld: int = 0
    final_group_count: int = 0


@dataclass
class PackageResult:
    order_slug: str
    order_dir: Path
    svg_path: Path
    dxf_path: Path
    png_path: Path
    jpg_path: Path
    zip_path: Path
    zip_bytes: bytes
    clean_stats: CleanStats
    dxf_red_entities: int = 0
    dxf_engine: str = "Inkscape CLI"
    jpg_bytes: bytes = b""
    file_sizes: dict[str, int] = field(default_factory=dict)
    saved_to_disk: bool = True


# ==============================================================================
# Bulut / Yerel Ortam ve Gizli Ayar Yardımcıları
# ==============================================================================
def get_secret(key: str, default: str = "") -> str:
    """
    Streamlit Secrets içinden güvenle değer okur.
    Yerel bilgisayarda secrets.toml yoksa hata vermez, varsayılan değeri döner.
    """
    try:
        if key in st.secrets:
            val = st.secrets[key]
            return str(val).strip() if val is not None else default
    except Exception:
        pass
    return default


def is_cloud_environment() -> bool:
    """Uygulamanın Streamlit Community Cloud veya benzeri bulut Linux ortamında çalışıp çalışmadığını algılar."""
    if os.name != "nt":
        if Path("/mount/src").exists():
            return True
        if os.getenv("STREAMLIT_SHARING_MODE") or os.getenv("STREAMLIT_CLOUD") or os.getenv("HOME") == "/home/appuser":
            return True
    return False


def can_write_directory(directory: Path) -> bool:
    """Hedef klasöre dosya yazma yetkisi olup olmadığını güvenli biçimde test eder."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".write_test_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def should_use_temp_storage() -> bool:
    """Bulut ortamında veya siparisler/ klasörü yazılabilir değilse geçici klasör (tempfile) kullanımına geçer."""
    if is_cloud_environment():
        return True
    return not can_write_directory(OUTPUT_ROOT)


def require_app_password() -> bool:
    """
    Streamlit Secrets içinde APP_PASSWORD tanımlıysa giriş ekranı gösterir.
    Yerel bilgisayarda (APP_PASSWORD tanımlı değilse) şifre sormadan doğrudan devam eder.
    Dönüş: Şifre korumasının aktif olup olmadığı (True/False).
    """
    expected_password = get_secret("APP_PASSWORD", "")
    if not expected_password:
        return False

    if st.session_state.get("authenticated", False):
        return True

    st.title("🔒 Etsy Lazer Ofis — Giriş")
    st.caption("Bu bulut üretim paneli şifre korumalıdır. Devam etmek için uygulama şifrenizi girin.")

    with st.form("login_form", clear_on_submit=False):
        entered = st.text_input("Uygulama Şifresi", type="password", placeholder="Şifrenizi girin...")
        submitted = st.form_submit_button("🔓 Giriş Yap", type="primary", width="stretch")

    if submitted:
        if entered and hmac.compare_digest(entered, expected_password):
            st.session_state["authenticated"] = True
            st.rerun()
        else:
            st.error("Hatalı şifre. Lütfen tekrar deneyin.")

    st.stop()


# ==============================================================================
# Yardımcı Fonksiyonlar
# ==============================================================================
def find_inkscape_path() -> Optional[Path]:
    """Hem Windows hem Linux (Streamlit Cloud) ortamlarında Inkscape CLI yolunu otomatik bulur."""
    candidates: list[Path] = []

    env_override = os.getenv("INKSCAPE_PATH", "").strip()
    if env_override:
        candidates.append(Path(env_override))

    # Önce PATH üzerinden ara (Linux /usr/bin/inkscape ve Windows PATH için)
    exe_names = ("inkscape", "inkscape.exe", "inkscape.com") if os.name == "nt" else ("inkscape",)
    for exe_name in exe_names:
        found = shutil.which(exe_name)
        if found:
            candidates.append(Path(found))

    if os.name == "nt":
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app_data = os.environ.get("LOCALAPPDATA", "")

        candidates.extend(
            [
                Path(program_files) / "Inkscape" / "bin" / "inkscape.exe",
                Path(program_files) / "Inkscape" / "inkscape.exe",
                Path(program_files_x86) / "Inkscape" / "bin" / "inkscape.exe",
                Path(program_files_x86) / "Inkscape" / "inkscape.exe",
                Path(r"C:\Program Files\Inkscape\bin\inkscape.exe"),
                Path(r"C:\Program Files (x86)\Inkscape\bin\inkscape.exe"),
            ]
        )

        if local_app_data:
            candidates.extend(
                [
                    Path(local_app_data) / "Programs" / "Inkscape" / "bin" / "inkscape.exe",
                    Path(local_app_data) / "Programs" / "Inkscape" / "inkscape.exe",
                ]
            )
    else:
        candidates.extend(
            [
                Path("/usr/bin/inkscape"),
                Path("/usr/local/bin/inkscape"),
                Path("/snap/bin/inkscape"),
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def convert_uploaded_bytes_to_clean_png(raw_bytes: bytes) -> bytes:
    """
    Yüklenen herhangi bir görsel formatını (.png, .jpg, .jfif, .webp, .avif, .heic, .heif,
    .bmp veya uzantısız dosyalar) uzantıya takılmadan açar, EXIF yönünü düzeltir ve
    temiz PNG baytlarına dönüştürür.
    """
    with Image.open(io.BytesIO(raw_bytes)) as opened:
        # Animasyonlu WEBP/GIF gelirse ilk kareyi kullan
        if getattr(opened, "is_animated", False):
            opened.seek(0)
        normalized = ImageOps.exif_transpose(opened)
        if normalized.mode in ("RGBA", "LA") or (
            normalized.mode == "P" and "transparency" in normalized.info
        ):
            normalized = normalized.convert("RGBA")
        else:
            normalized = normalized.convert("RGB")
        png_buffer = io.BytesIO()
        normalized.save(png_buffer, format="PNG")
        return png_buffer.getvalue()


def validate_uploaded_file(
    uploaded_file,
    allow_svg: bool = False,
) -> tuple[bool, bool, str, Optional[bytes]]:
    """
    Yüklenen dosyanın türünü uzantıya takılmadan Python içinde doğrular (Android Chrome
    ve Gemini'den indirilen .webp/.avif/.heic/.jfif/uzantısız dosyalarla tam uyumludur).
    Görsel dosyaları işlem ve önizleme öncesi otomatik olarak temiz PNG baytlarına çevrilir.
    Dönüş: (gecerli_mi, svg_mi, hata_mesaji, temiz_png_bytes)
    """
    if uploaded_file is None:
        return False, False, "", None

    filename = getattr(uploaded_file, "name", "") or ""
    ext = Path(filename).suffix.lower()
    raw_bytes = uploaded_file.getvalue()

    if not raw_bytes:
        return False, False, "Yüklenen dosya boş görünüyor. Lütfen geçerli bir dosya seçin.", None

    head_text = raw_bytes[:2048].decode("utf-8", errors="ignore").lstrip().lower()
    looks_like_svg = "<svg" in head_text

    if ext == ".svg" or looks_like_svg:
        if not allow_svg:
            return (
                False,
                False,
                "Bu sekmede SVG yerine fotoğraf veya logo görseli yüklemeniz gerekir "
                "(PNG, JPG, WEBP, AVIF, HEIC vb.). Ham SVG işlemek için Sekme 1'i kullanabilirsiniz.",
                None,
            )
        try:
            root = ET.fromstring(raw_bytes)
            if local_tag_name(root.tag) != "svg":
                return False, False, "Yüklenen SVG dosyası geçerli bir `<svg>` kök etiketi içermiyor.", None
        except ET.ParseError:
            return False, False, "Yüklenen SVG dosyası bozuk veya geçersiz XML biçiminde.", None
        return True, True, "", None

    # Uzantıya bakmadan Pillow + pillow-heif ile açılabilen tüm görselleri kabul et ve temiz PNG'ye çevir
    try:
        clean_png_bytes = convert_uploaded_bytes_to_clean_png(raw_bytes)
        return True, False, "", clean_png_bytes
    except Exception:
        hint = "SVG veya herhangi bir görsel (PNG, JPG, JFIF, WEBP, AVIF, HEIC, BMP)" if allow_svg else "herhangi bir görsel (PNG, JPG, JFIF, WEBP, AVIF, HEIC, BMP)"
        return (
            False,
            False,
            f"'{filename or 'Dosya'}' açılamadı. Lütfen geçerli bir {hint} yükleyin.",
            None,
        )


def sanitize_order_name(name: str) -> str:
    """Sipariş adını güvenli dosya/klasör adına dönüştürür."""
    cleaned = name.strip().translate(TURKISH_CHAR_MAP)
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_-")
    return cleaned or "siparis"


def local_tag_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def parse_style(style_str: str) -> dict[str, str]:
    styles: dict[str, str] = {}
    if not style_str:
        return styles
    for chunk in style_str.split(";"):
        if ":" not in chunk:
            continue
        k, v = chunk.split(":", 1)
        k = k.strip().lower()
        v = v.strip()
        if k:
            styles[k] = v
    return styles


def serialize_style(styles: dict[str, str]) -> str:
    return ";".join(f"{k}:{v}" for k, v in styles.items() if v)


def parse_rgb_color(color_value: Optional[str]) -> Optional[tuple[int, int, int]]:
    """Renk değerini (R, G, B) demetine çevirir. Tanınamazsa None döner."""
    if not color_value:
        return None
    val = color_value.strip().lower()
    if val in ("none", "transparent", "inherit", "currentcolor"):
        return None
    if val == "white":
        return (255, 255, 255)
    if val == "black":
        return (0, 0, 0)

    hex_match = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})", val)
    if hex_match:
        h = hex_match.group(1)
        if len(h) in (3, 4):
            r = int(h[0] * 2, 16)
            g = int(h[1] * 2, 16)
            b = int(h[2] * 2, 16)
            return (r, g, b)
        r = int(h[0:2], 16)
        g = int(h[2:4], 16)
        b = int(h[4:6], 16)
        return (r, g, b)

    rgb_match = re.fullmatch(
        r"rgba?\(\s*([0-9.]+%?)\s*,\s*([0-9.]+%?)\s*,\s*([0-9.]+%?)(?:\s*,\s*[0-9.]+%?)?\s*\)",
        val,
    )
    if rgb_match:
        channels: list[int] = []
        for raw_c in rgb_match.groups():
            if raw_c.endswith("%"):
                channels.append(int(round(float(raw_c[:-1]) * 2.55)))
            else:
                channels.append(int(round(float(raw_c))))
        return (channels[0], channels[1], channels[2])

    return None


def is_white_or_near_white(color_value: Optional[str], threshold: int = 240) -> bool:
    """#ffffff veya RGB > 240 olan beyaz/beyaza yakın renkleri tespit eder."""
    rgb = parse_rgb_color(color_value)
    if rgb is None:
        return False
    return rgb[0] > threshold and rgb[1] > threshold and rgb[2] > threshold


def prepare_binary_input_image(
    image: Image.Image,
    apply_threshold: bool = True,
    threshold_value: int = 160,
    upscale_factor: int = 1,
    max_upscaled_side: int = 9000,
) -> tuple[Image.Image, tuple[int, int]]:
    """
    Şeffaf alanları beyaza oturtur, isteğe bağlı olarak Lanczos ile büyütür (ince detayları
    korumak için 3x büyütme) ve yüksek kontrastlı saf siyah-beyaz çizime dönüştürür.
    Dönüş: (hazırlanmış_görsel, orijinal_boyut)
    """
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        composited = Image.alpha_composite(bg, rgba).convert("RGB")
    else:
        composited = image.convert("RGB")

    orig_w, orig_h = composited.size

    if upscale_factor > 1:
        target_w = orig_w * upscale_factor
        target_h = orig_h * upscale_factor
        longest = max(target_w, target_h)
        if longest > max_upscaled_side:
            scale = max_upscaled_side / float(longest)
            target_w = max(orig_w, int(round(target_w * scale)))
            target_h = max(orig_h, int(round(target_h * scale)))
        if (target_w, target_h) != (orig_w, orig_h):
            composited = composited.resize((target_w, target_h), Image.Resampling.LANCZOS)

    if not apply_threshold:
        return composited, (orig_w, orig_h)

    gray = ImageOps.grayscale(composited)
    bw = gray.point(lambda px: 0 if px < threshold_value else 255, mode="L")
    return bw.convert("RGB"), (orig_w, orig_h)


def _restore_svg_dimensions(svg_path: Path, orig_w: int, orig_h: int, traced_w: int, traced_h: int) -> None:
    """
    3x büyütülerek vektörleştirilen SVG'nin iç koordinat hassasiyetini (viewBox) koruyup
    fiziksel width/height değerlerini orijinal boyuta geri çeker.
    """
    if (orig_w, orig_h) == (traced_w, traced_h):
        return
    tree = ET.parse(svg_path)
    root = tree.getroot()
    if "viewBox" not in root.attrib:
        root.set("viewBox", f"0 0 {traced_w} {traced_h}")
    root.set("width", str(orig_w))
    root.set("height", str(orig_h))
    tree.write(svg_path, encoding="utf-8", xml_declaration=True)


def _max_group_depth(element: ET.Element, current_depth: int = 0) -> int:
    """SVG içindeki en derin <g> grup katmanı sayısını hesaplar."""
    max_depth = current_depth
    for child in element:
        next_depth = current_depth + 1 if local_tag_name(child.tag) == "g" else current_depth
        child_depth = _max_group_depth(child, next_depth)
        if child_depth > max_depth:
            max_depth = child_depth
    return max_depth


def weld_svg_to_single_path(
    input_svg_path: Path,
    output_svg_path: Path,
    inkscape_exe: Path,
) -> tuple[int, int]:
    """
    Inkscape CLI kullanarak SVG'deki tüm grupları (<g>) çözer, tüm şekilleri yola
    çevirir ve Kaynak (Weld / path-union) işlemiyle tek bir birleşik <path> (tek katman)
    haline getirir. Sonuçtaki (path_sayisi, grup_sayisi) demetini döner.
    """
    tree = ET.parse(input_svg_path)
    root = tree.getroot()
    ungroup_passes = max(3, _max_group_depth(root) + 2)

    ungroup_actions = "select-all:groups;selection-ungroup;" * ungroup_passes
    actions = (
        f"{ungroup_actions}"
        "select-all:no-groups;object-to-path;path-union;"
        "export-plain-svg;export-do"
    )

    run_inkscape_command(
        inkscape_exe,
        [
            str(input_svg_path),
            "--export-type=svg",
            "--export-plain-svg",
            f"--export-filename={output_svg_path}",
            f"--actions={actions}",
        ],
    )

    if not output_svg_path.is_file() or output_svg_path.stat().st_size == 0:
        raise RuntimeError("Inkscape Kaynak (path-union) işlemi sonucu SVG oluşturulamadı.")

    # Kaynak sonrası XML normalizasyonu: boş <defs>/<g> sil, tüm stroke izlerini temizle, saf siyah dolgu ata
    welded_tree = ET.parse(output_svg_path)
    welded_root = welded_tree.getroot()

    for key in list(welded_root.attrib.keys()):
        if key.lower() in STROKE_KEYS:
            del welded_root.attrib[key]

    def normalize_welded(parent: ET.Element) -> None:
        for child in list(parent):
            tag = local_tag_name(child.tag)
            if tag in ("defs", "metadata") and len(child) == 0:
                parent.remove(child)
                continue
            if tag == "g":
                normalize_welded(child)
                if len(child) == 0:
                    parent.remove(child)
                continue
            if tag in DRAWABLE_TAGS:
                styles = parse_style(child.attrib.get("style", ""))
                for key in list(child.attrib.keys()):
                    if key.lower() in STROKE_KEYS:
                        del child.attrib[key]
                for key in list(styles.keys()):
                    if key in STROKE_KEYS or key == "fill":
                        del styles[key]
                if styles:
                    child.set("style", serialize_style(styles))
                elif "style" in child.attrib:
                    del child.attrib["style"]
                child.set("fill", "#000000")

    normalize_welded(welded_root)
    welded_tree.write(output_svg_path, encoding="utf-8", xml_declaration=True)

    final_paths = sum(1 for el in welded_root.iter() if local_tag_name(el.tag) == "path")
    final_groups = sum(1 for el in welded_root.iter() if local_tag_name(el.tag) == "g")
    return final_paths, final_groups


def clean_svg_for_laser(
    raw_svg_path: Path,
    clean_svg_path: Path,
    inkscape_exe: Optional[Path] = None,
) -> CleanStats:
    """
    VTracer'dan çıkan SVG'yi XML olarak açar:
    - Beyaz ve beyaza yakın dolguları (#ffffff ve RGB > 240) siler.
    - Tüm stroke (kontür) özelliklerini ve sadece kontür içeren şekilleri siler.
    - Inkscape CLI verildiğinde tüm grupları (<g>) çözüp Kaynak (Weld / path-union)
      işlemi uygulayarak tek bir birleşik siyah <path> (tek katman) üretir.
    """
    tree = ET.parse(raw_svg_path)
    root = tree.getroot()

    # viewBox eksikse width/height üzerinden ekle (Inkscape DXF/PNG ölçeklemesi için önemli)
    if "viewBox" not in root.attrib:
        raw_w = re.sub(r"[^0-9.]", "", root.attrib.get("width", ""))
        raw_h = re.sub(r"[^0-9.]", "", root.attrib.get("height", ""))
        if raw_w and raw_h:
            root.set("viewBox", f"0 0 {raw_w} {raw_h}")

    removed_white = 0
    removed_strokes_or_empty = 0
    paths_before_weld = 0

    def process_node(parent: ET.Element, inherited_fill: Optional[str]) -> None:
        nonlocal removed_white, removed_strokes_or_empty, paths_before_weld

        for child in list(parent):
            tag = local_tag_name(child.tag)

            # Stil ve doğrudan özniteliklerdeki tüm stroke kurallarını temizle
            styles = parse_style(child.attrib.get("style", ""))
            had_stroke = False
            for key in list(child.attrib.keys()):
                if key.lower() in STROKE_KEYS:
                    del child.attrib[key]
                    had_stroke = True
            for key in list(styles.keys()):
                if key in STROKE_KEYS:
                    del styles[key]
                    had_stroke = True

            own_fill = styles.get("fill") or child.attrib.get("fill")
            effective_fill = own_fill if own_fill is not None else inherited_fill

            if tag in ("g", "svg"):
                # Grup üzerinde gereksiz fill varsa güncelleyip alt düğümlere in
                if styles:
                    child.set("style", serialize_style(styles))
                elif "style" in child.attrib:
                    del child.attrib["style"]

                process_node(child, effective_fill)

                # İçinde eleman kalmayan boş grupları sil
                if tag == "g" and len(child) == 0:
                    parent.remove(child)
                continue

            if tag not in DRAWABLE_TAGS:
                continue

            # line/polyline yalnızca kontür taşır; kontürler silindiği için kaldırılır
            if tag in ("line", "polyline"):
                parent.remove(child)
                removed_strokes_or_empty += 1
                continue

            # Tamamen saydam dolgulu elemanları sil
            fill_opacity_raw = styles.get("fill-opacity") or child.attrib.get("fill-opacity")
            opacity_raw = styles.get("opacity") or child.attrib.get("opacity")
            try:
                if (fill_opacity_raw is not None and float(fill_opacity_raw) <= 0.0) or (
                    opacity_raw is not None and float(opacity_raw) <= 0.0
                ):
                    parent.remove(child)
                    removed_strokes_or_empty += 1
                    continue
            except ValueError:
                pass

            # Dolgusu "none" veya "transparent" olan (yalnızca kontür) şekilleri sil
            if effective_fill is not None and effective_fill.strip().lower() in ("none", "transparent"):
                parent.remove(child)
                removed_strokes_or_empty += 1
                continue

            # Beyaz veya beyaza yakın (#ffffff / RGB > 240) arka plan dolgularını sil
            if is_white_or_near_white(effective_fill, threshold=240):
                parent.remove(child)
                removed_white += 1
                continue

            # Temiz siyah dolgu ata, tüm stroke izlerini sil
            styles.pop("fill", None)
            if styles:
                child.set("style", serialize_style(styles))
            elif "style" in child.attrib:
                del child.attrib["style"]

            child.set("fill", "#000000")
            if had_stroke:
                removed_strokes_or_empty += 1
            paths_before_weld += 1

    process_node(root, inherited_fill=None)

    # Kök elemandaki olası stroke özniteliklerini de temizle
    for key in list(root.attrib.keys()):
        if key.lower() in STROKE_KEYS:
            del root.attrib[key]

    if inkscape_exe is not None and paths_before_weld > 0:
        with tempfile.TemporaryDirectory(prefix="etsy_weld_") as weld_tmp_str:
            pre_weld_svg = Path(weld_tmp_str) / "pre_weld.svg"
            tree.write(pre_weld_svg, encoding="utf-8", xml_declaration=True)
            final_paths, final_groups = weld_svg_to_single_path(
                pre_weld_svg,
                clean_svg_path,
                inkscape_exe,
            )
    else:
        tree.write(clean_svg_path, encoding="utf-8", xml_declaration=True)
        final_paths = paths_before_weld
        final_groups = sum(1 for el in root.iter() if local_tag_name(el.tag) == "g")

    return CleanStats(
        kept_paths=final_paths,
        removed_white=removed_white,
        removed_strokes_or_empty=removed_strokes_or_empty,
        paths_before_weld=paths_before_weld,
        final_group_count=final_groups,
    )


def _build_inkscape_env() -> Optional[dict[str, str]]:
    """
    Headless Linux (Streamlit Cloud) üzerinde Inkscape CLI'ın salt-okunur ev dizini,
    DBus veya X11 DISPLAY hatalarına takılmadan çalışması için yazılabilir geçici ortam hazırlar.
    Windows'ta None dönerek mevcut sistem ortamını korur.
    """
    if os.name == "nt":
        return None

    env = os.environ.copy()
    ink_tmp = Path(tempfile.gettempdir()) / "etsy_lazer_inkscape_runtime"
    xdg_config = ink_tmp / "config"
    xdg_cache = ink_tmp / "cache"
    xdg_runtime = ink_tmp / "runtime"
    for folder in (xdg_config, xdg_cache, xdg_runtime):
        folder.mkdir(parents=True, exist_ok=True)

    env.setdefault("XDG_CONFIG_HOME", str(xdg_config))
    env.setdefault("XDG_CACHE_HOME", str(xdg_cache))
    env.setdefault("XDG_RUNTIME_DIR", str(xdg_runtime))
    env["INKSCAPE_PROFILE_DIR"] = str(xdg_config / "inkscape")
    env["DBUS_SESSION_BUS_ADDRESS"] = ""
    env.pop("DISPLAY", None)
    return env


def run_inkscape_command(inkscape_exe: Path, args: list[str]) -> None:
    """Inkscape CLI komutunu Windows (penceresiz) ve headless Linux üzerinde güvenle çalıştırır."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    cmd = [str(inkscape_exe), *args]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
        env=_build_inkscape_env(),
        timeout=120,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Inkscape hatası (kod {result.returncode}): {details}")


DXF_DRAWABLE_ENTITIES = {
    "LINE",
    "POLYLINE",
    "LWPOLYLINE",
    "SPLINE",
    "ARC",
    "CIRCLE",
    "ELLIPSE",
    "SOLID",
    "3DFACE",
    "INSERT",
}


def set_dxf_color_red(dxf_path: Path) -> int:
    """
    Üretilen DXF dosyasındaki tüm çizgi/yol nesnelerinin rengini
    AutoCAD Color Index 1 (ACI 1 = Kırmızı / RGB 255,0,0) olarak ayarlar.
    DXF R12 (AC1009) ve üstü sürümlerle tam uyumludur.
    Dönüş: Kırmızı yapılan çizgi/yol nesnesi sayısı.
    """
    raw_text = dxf_path.read_text(encoding="utf-8", errors="ignore")
    newline = "\r\n" if "\r\n" in raw_text else "\n"
    lines = raw_text.splitlines()
    if len(lines) % 2 != 0:
        lines.append("")

    pairs: list[tuple[str, str]] = [(lines[i], lines[i + 1]) for i in range(0, len(lines), 2)]

    out_pairs: list[tuple[str, str]] = []
    current_section = ""
    colored_entities = 0
    idx = 0
    n = len(pairs)

    while idx < n:
        code, value = pairs[idx]
        code_s = code.strip()
        val_u = value.strip().upper()

        # Bölüm başlangıcı (0 / SECTION -> 2 / <AD>)
        if code_s == "0" and val_u == "SECTION" and idx + 1 < n and pairs[idx + 1][0].strip() == "2":
            current_section = pairs[idx + 1][1].strip().upper()
            out_pairs.append(pairs[idx])
            out_pairs.append(pairs[idx + 1])
            idx += 2
            continue

        if code_s == "0" and val_u == "ENDSEC":
            current_section = ""
            out_pairs.append(pairs[idx])
            idx += 1
            continue

        # TABLES -> LAYER satırlarındaki renk kodunu da ACI 1 yap
        if current_section == "TABLES" and code_s == "0" and val_u == "LAYER":
            layer_pairs = [pairs[idx]]
            idx += 1
            while idx < n and pairs[idx][0].strip() != "0":
                layer_pairs.append(pairs[idx])
                idx += 1
            updated_layer: list[tuple[str, str]] = []
            for lc, lv in layer_pairs:
                if lc.strip() == "62":
                    updated_layer.append((lc, "1"))
                elif lc.strip() == "420":
                    updated_layer.append((lc, "16711680"))
                else:
                    updated_layer.append((lc, lv))
            out_pairs.extend(updated_layer)
            continue

        # ENTITIES / BLOCKS içindeki tüm çizilebilir yolları ACI 1 (RGB 255,0,0) yap
        if current_section in ("ENTITIES", "BLOCKS") and code_s == "0" and val_u in DXF_DRAWABLE_ENTITIES:
            ent_pairs = [pairs[idx]]
            idx += 1
            while idx < n and pairs[idx][0].strip() != "0":
                ent_pairs.append(pairs[idx])
                idx += 1

            has_62 = any(ec.strip() == "62" for ec, _ in ent_pairs)
            updated_ent: list[tuple[str, str]] = []
            inserted_62 = False

            for ec, ev in ent_pairs:
                ec_s = ec.strip()
                if ec_s == "62":
                    updated_ent.append((ec, "1"))
                elif ec_s == "420":
                    updated_ent.append((ec, "16711680"))
                else:
                    updated_ent.append((ec, ev))
                    if not has_62 and not inserted_62 and ec_s == "8":
                        updated_ent.append(("62", "1"))
                        inserted_62 = True

            if not has_62 and not inserted_62:
                # 8 (katman) kodu yoksa doğrudan 0/<ENTITY> çiftinden hemen sonra ekle
                updated_ent.insert(1, ("62", "1"))

            out_pairs.extend(updated_ent)
            colored_entities += 1
            continue

        out_pairs.append(pairs[idx])
        idx += 1

    out_lines: list[str] = []
    for c, v in out_pairs:
        out_lines.append(c)
        out_lines.append(v)

    dxf_path.write_text(newline.join(out_lines) + newline, encoding="utf-8")
    return colored_entities


def _parse_svg_length_mm(raw_val: Optional[str]) -> Optional[float]:
    """SVG width/height değerini milimetreye çevirir (96 DPI standart CSS piksel)."""
    if not raw_val:
        return None
    m = re.fullmatch(r"\s*([0-9.]+)\s*([a-z%]*)\s*", raw_val.lower())
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit == "mm":
        return num
    if unit == "cm":
        return num * 10.0
    if unit == "in":
        return num * 25.4
    if unit == "pt":
        return num * (25.4 / 72.0)
    if unit == "pc":
        return num * (25.4 / 6.0)
    if unit in ("", "px"):
        return num * (25.4 / 96.0)
    return None


def convert_svg_to_dxf_python(
    svg_path: Path,
    dxf_path: Path,
    dxf_red_lines: bool = False,
) -> int:
    """
    Saf Python (svgpathtools + ezdxf) ile temizlenmiş SVG yollarını pürüzsüz kapalı
    LWPOLYLINE nesneleri olarak DXF formatına çevirir.
    Inkscape DXF eklentisinin çalışmadığı Linux/bulut sunucularında kalıcı yedek motor olarak kullanılır.
    Kırmızı DXF seçiliyse tüm kesim yolları AutoCAD Color Index 1 (RGB 255,0,0) atanır.
    Dönüş: Oluşturulan LWPOLYLINE sayısı.
    """
    tree = ET.parse(svg_path)
    root = tree.getroot()

    # viewBox ve fiziksel mm ölçeğini belirle
    vb_min_x = 0.0
    vb_min_y = 0.0
    vb_w: Optional[float] = None
    vb_h: Optional[float] = None

    raw_vb = root.attrib.get("viewBox", "").strip()
    if raw_vb:
        parts = [float(p) for p in re.split(r"[\s,]+", raw_vb) if p]
        if len(parts) == 4 and parts[2] > 0 and parts[3] > 0:
            vb_min_x, vb_min_y, vb_w, vb_h = parts

    width_mm = _parse_svg_length_mm(root.attrib.get("width"))
    height_mm = _parse_svg_length_mm(root.attrib.get("height"))

    parsed_paths = []
    for el in root.iter():
        if local_tag_name(el.tag) == "path":
            d_attr = el.attrib.get("d", "").strip()
            if d_attr:
                parsed_paths.append(parse_svg_path(d_attr))

    if not parsed_paths:
        raise RuntimeError("SVG içinde DXF'ye aktarılacak <path> verisi bulunamadı.")

    # viewBox yoksa sınır kutusundan (bbox) hesapla
    if vb_w is None or vb_h is None:
        xs_min, xs_max, ys_min, ys_max = [], [], [], []
        for p in parsed_paths:
            if len(p) > 0:
                xmin, xmax, ymin, ymax = p.bbox()
                xs_min.append(xmin)
                xs_max.append(xmax)
                ys_min.append(ymin)
                ys_max.append(ymax)
        if not xs_min:
            raise RuntimeError("SVG yolları boş olduğu için DXF üretilemedi.")
        vb_min_x = min(xs_min)
        vb_min_y = min(ys_min)
        vb_w = max(max(xs_max) - vb_min_x, 1.0)
        vb_h = max(max(ys_max) - vb_min_y, 1.0)

    if width_mm is not None and height_mm is not None:
        scale_x = width_mm / vb_w
        scale_y = height_mm / vb_h
    elif width_mm is not None:
        scale_x = scale_y = width_mm / vb_w
    elif height_mm is not None:
        scale_x = scale_y = height_mm / vb_h
    else:
        scale_x = scale_y = 25.4 / 96.0

    # Eğri örnekleme hassasiyeti (pürüzsüz lazer kesim eğrileri için uyarlamalı adım)
    diag = math.hypot(vb_w, vb_h)
    target_step = max(diag / 450.0, 0.35)

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # Milimetre (mm)
    aci_color = 1 if dxf_red_lines else 7
    layer_name = "CUT" if dxf_red_lines else "Layer 1"
    if layer_name not in doc.layers:
        doc.layers.add(layer_name, color=aci_color)
    else:
        doc.layers.get(layer_name).color = aci_color

    msp = doc.modelspace()
    dxf_attribs = {"layer": layer_name, "color": aci_color}

    def to_dxf_xy(pt: complex) -> tuple[float, float]:
        x = (pt.real - vb_min_x) * scale_x
        # SVG Y aşağı artar; DXF/CAD Y yukarı artar
        y = (vb_h - (pt.imag - vb_min_y)) * scale_y
        return (round(x, 6), round(y, 6))

    entity_count = 0
    for svg_path_obj in parsed_paths:
        if len(svg_path_obj) == 0:
            continue
        for subpath in svg_path_obj.continuous_subpaths():
            if len(subpath) == 0:
                continue

            pts: list[tuple[float, float]] = [to_dxf_xy(subpath[0].start)]
            for seg in subpath:
                if isinstance(seg, SvgLine):
                    end_xy = to_dxf_xy(seg.end)
                    if math.hypot(end_xy[0] - pts[-1][0], end_xy[1] - pts[-1][1]) > 1e-5:
                        pts.append(end_xy)
                else:
                    try:
                        seg_len = seg.length(error=1e-3)
                    except Exception:
                        seg_len = abs(seg.end - seg.start)
                    steps = max(8, min(64, int(math.ceil(seg_len / target_step))))
                    for step_idx in range(1, steps + 1):
                        t = step_idx / float(steps)
                        xy = to_dxf_xy(seg.point(t))
                        if math.hypot(xy[0] - pts[-1][0], xy[1] - pts[-1][1]) > 1e-5:
                            pts.append(xy)

            if len(pts) < 2:
                continue

            is_closed = bool(subpath.isclosed()) or (
                math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-3
            )
            if is_closed and len(pts) > 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-4:
                pts.pop()

            if len(pts) < 2:
                continue

            msp.add_lwpolyline(pts, close=is_closed, dxfattribs=dxf_attribs)
            entity_count += 1

    if entity_count == 0:
        raise RuntimeError("Python DXF dönüştürücü hiç geçerli kesim yolu üretemedi.")

    doc.saveas(str(dxf_path))
    return entity_count


def export_svg_to_four_formats_and_zip(
    raw_svg_path: Path,
    order_name: str,
    inkscape_exe: Path,
    dxf_red_lines: bool = False,
    use_temp_dir: Optional[bool] = None,
) -> PackageResult:
    """
    Ham SVG dosyasını temizler (beyaz alanlar + stroke silinir, Inkscape Kaynak / path-union
    ile tek <path> haline getirilir) ve 4 lazer kesim formatı (SVG, DXF, 300 DPI şeffaf PNG,
    beyaz arka planlı JPG) ile ZIP paketi üretir.
    Bulut ortamında veya yazma izni olmayan disklerde geçici klasörde (tempfile) güvenle çalışır.
    """
    order_slug = sanitize_order_name(order_name)
    ephemeral_mode = should_use_temp_storage() if use_temp_dir is None else use_temp_dir

    def _run_in_dir(work_dir: Path, persist_zip: bool) -> PackageResult:
        svg_path = work_dir / f"{order_slug}.svg"
        dxf_path = work_dir / f"{order_slug}.dxf"
        png_path = work_dir / f"{order_slug}.png"
        jpg_path = work_dir / f"{order_slug}.jpg"
        zip_path = work_dir / f"{order_slug}.zip"

        # 1) SVG'yi XML olarak temizle + Inkscape CLI ile grupları çözüp Kaynak (path-union) uygula
        clean_stats = clean_svg_for_laser(raw_svg_path, svg_path, inkscape_exe=inkscape_exe)

        if clean_stats.kept_paths == 0:
            raise ValueError(
                "Temizleme sonrası siyah kesim yolu kalmadı. Lütfen siyah-beyaz kontrastı yüksek bir çizim veya geçerli bir SVG yükleyin."
            )

        # 2) Lazer kesime uyumlu DXF üret:
        #    Önce Inkscape CLI dene; hata verirse veya boş/geçersiz DXF çıkarsa otomatik
        #    saf Python (svgpathtools + ezdxf) motoruna düş.
        dxf_engine = "Inkscape CLI"
        dxf_red_entities = 0
        inkscape_dxf_ok = False

        try:
            run_inkscape_command(
                inkscape_exe,
                [
                    str(svg_path),
                    "--export-type=dxf",
                    f"--export-filename={dxf_path}",
                ],
            )
            if dxf_path.is_file() and dxf_path.stat().st_size > 0:
                dxf_check = dxf_path.read_text(encoding="utf-8", errors="ignore")
                if "ENTITIES" in dxf_check and "EOF" in dxf_check:
                    inkscape_dxf_ok = True
        except Exception:
            inkscape_dxf_ok = False

        if inkscape_dxf_ok:
            if dxf_red_lines:
                dxf_red_entities = set_dxf_color_red(dxf_path)
        else:
            dxf_path.unlink(missing_ok=True)
            py_entity_count = convert_svg_to_dxf_python(
                svg_path=svg_path,
                dxf_path=dxf_path,
                dxf_red_lines=dxf_red_lines,
            )
            dxf_engine = "Python (svgpathtools + ezdxf)"
            if dxf_red_lines:
                dxf_red_entities = py_entity_count

        if not dxf_path.is_file() or dxf_path.stat().st_size == 0:
            raise RuntimeError("DXF dosyası oluşturulamadı veya boş çıktı verdi.")

        # 3) Inkscape CLI ile 300 DPI şeffaf arka planlı PNG üret
        run_inkscape_command(
            inkscape_exe,
            [
                str(svg_path),
                "--export-type=png",
                f"--export-filename={png_path}",
                "--export-dpi=300",
                "--export-background=#ffffff",
                "--export-background-opacity=0.0",
            ],
        )
        if not png_path.is_file() or png_path.stat().st_size == 0:
            raise RuntimeError("Inkscape 300 DPI PNG dosyası oluşturulamadı.")

        # 4) 300 DPI şeffaf PNG'den saf beyaz arka planlı yüksek kaliteli JPG üret
        with Image.open(png_path) as transparent_png:
            rgba = transparent_png.convert("RGBA")
            white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            composed_rgb = Image.alpha_composite(white_bg, rgba).convert("RGB")
            composed_rgb.save(
                jpg_path,
                format="JPEG",
                quality=95,
                subsampling=0,
                dpi=(300, 300),
            )

        # 5) 4 dosyayı tek bir ZIP dosyasında topla ve belleğe al
        file_sizes: dict[str, int] = {}
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in (svg_path, dxf_path, png_path, jpg_path):
                file_sizes[file_path.name] = file_path.stat().st_size
                zf.write(file_path, arcname=file_path.name)

        zip_bytes = zip_buffer.getvalue()
        jpg_bytes = jpg_path.read_bytes()

        if persist_zip:
            zip_path.write_bytes(zip_bytes)

        return PackageResult(
            order_slug=order_slug,
            order_dir=work_dir,
            svg_path=svg_path,
            dxf_path=dxf_path,
            png_path=png_path,
            jpg_path=jpg_path,
            zip_path=zip_path,
            zip_bytes=zip_bytes,
            clean_stats=clean_stats,
            dxf_red_entities=dxf_red_entities,
            dxf_engine=dxf_engine,
            jpg_bytes=jpg_bytes,
            file_sizes=file_sizes,
            saved_to_disk=persist_zip,
        )

    if not ephemeral_mode:
        try:
            order_dir = OUTPUT_ROOT / order_slug
            order_dir.mkdir(parents=True, exist_ok=True)
            return _run_in_dir(order_dir, persist_zip=True)
        except OSError:
            # Disk yazma yetki hatası olursa otomatik geçici klasöre düş
            pass

    with tempfile.TemporaryDirectory(prefix="etsy_lazer_cloud_") as cloud_tmp_dir:
        return _run_in_dir(Path(cloud_tmp_dir), persist_zip=False)


def export_raw_svg_bytes_and_zip(
    svg_bytes: bytes,
    order_name: str,
    inkscape_exe: Path,
    dxf_red_lines: bool = False,
) -> PackageResult:
    """
    Doğrudan yüklenen ham SVG dosyasını (örn. Vectorizer.ai çıktısı) VTracer adımını atlayarak
    temizleme + Kaynak (Weld) + 4 format paketleme hattından geçirir.
    """
    with tempfile.TemporaryDirectory(prefix="etsy_raw_svg_") as tmp_dir_str:
        tmp_raw_svg = Path(tmp_dir_str) / "uploaded_raw.svg"
        tmp_raw_svg.write_bytes(svg_bytes)
        return export_svg_to_four_formats_and_zip(
            raw_svg_path=tmp_raw_svg,
            order_name=order_name,
            inkscape_exe=inkscape_exe,
            dxf_red_lines=dxf_red_lines,
        )


def export_four_formats_and_zip(
    input_image: Image.Image,
    order_name: str,
    inkscape_exe: Path,
    filter_speckle: int = 0,
    apply_threshold: bool = True,
    threshold_value: int = 160,
    logo_fine_detail: bool = True,
    dxf_red_lines: bool = False,
) -> PackageResult:
    """
    Siyah-beyaz piksel çizimi (PNG/JPG/WEBP/BMP) VTracer ile SVG'ye çevirir,
    ardından temizleme + Kaynak (Weld) + 4 lazer kesim formatı ve ZIP paketini üretir.
    Logo / İnce Detay Modu açıkken görsel 3x büyütülür ve filter_speckle=0 uygulanır.
    """
    upscale_factor = 3 if logo_fine_detail else 1
    effective_speckle = 0 if logo_fine_detail else int(filter_speckle)
    corner_threshold = 45 if logo_fine_detail else 60
    length_threshold = 2.0 if logo_fine_detail else 4.0
    splice_threshold = 30 if logo_fine_detail else 45

    prepared_img, (orig_w, orig_h) = prepare_binary_input_image(
        input_image,
        apply_threshold=apply_threshold,
        threshold_value=threshold_value,
        upscale_factor=upscale_factor,
    )
    traced_w, traced_h = prepared_img.size

    with tempfile.TemporaryDirectory(prefix="etsy_lazer_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        tmp_input_png = tmp_dir / "input.png"
        tmp_raw_svg = tmp_dir / "raw.svg"

        prepared_img.save(tmp_input_png, format="PNG")

        # VTracer ile binary (siyah-beyaz) modda SVG'ye çevir
        if hasattr(vtracer, "Config") and hasattr(vtracer, "convert_file"):
            cfg = vtracer.Config.bw()
            cfg.filter_speckle = effective_speckle
            cfg.binary_threshold = int(threshold_value)
            cfg.corner_threshold = corner_threshold
            cfg.length_threshold = length_threshold
            cfg.splice_threshold = splice_threshold
            cfg.path_precision = 3
            vtracer.convert_file(str(tmp_input_png), str(tmp_raw_svg), config=cfg)
        else:
            vtracer.convert_image_to_svg_py(
                str(tmp_input_png),
                str(tmp_raw_svg),
                colormode="binary",
                hierarchical="stacked",
                mode="spline",
                filter_speckle=effective_speckle,
                corner_threshold=corner_threshold,
                length_threshold=length_threshold,
                splice_threshold=splice_threshold,
                path_precision=3,
            )

        # 3x büyütme yapıldıysa yüksek çözünürlüklü viewBox'ı koruyarak orijinal boyutu geri yükle
        _restore_svg_dimensions(tmp_raw_svg, orig_w, orig_h, traced_w, traced_h)

        return export_svg_to_four_formats_and_zip(
            raw_svg_path=tmp_raw_svg,
            order_name=order_name,
            inkscape_exe=inkscape_exe,
            dxf_red_lines=dxf_red_lines,
        )


def generate_laser_drawings_with_gemini(
    api_key: str,
    source_image: Image.Image,
    model_name: str,
    extra_note: str = "",
) -> list[tuple[str, Image.Image]]:
    """
    Gemini API kullanarak müşteri fotoğrafından/logosundan 2 farklı siyah-beyaz,
    yüksek kontrastlı lazer kesim çizimi üretir.
    """
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key.strip())
    rgb_source = source_image.convert("RGB")

    extra_clause = f" Additional user requirement: {extra_note.strip()}." if extra_note.strip() else ""

    prompt_variants = [
        (
            "Alternatif 1 — Temiz Siluet & Vektör Kesim",
            (
                "Convert this photo/logo into a clean, professional black-and-white vector-style laser cutting "
                "design. Use ONLY solid pure black (#000000) shapes on a pure white (#FFFFFF) background. "
                "Bold, smooth, well-connected silhouette lines suitable for wood or acrylic laser cutting. "
                "NO gray tones, NO gradients, NO shading, NO halftone dots, NO thin fragile stray lines, "
                "NO border frame, NO watermarks or text unless part of the original logo."
                + extra_clause
            ),
        ),
        (
            "Alternatif 2 — Detaylı Stencil (Şablon) Çizim",
            (
                "Transform this photo/logo into a high-contrast black-and-white stencil illustration optimized "
                "for laser cutting and engraving. Use strictly pure black (#000000) ink on a pure white (#FFFFFF) "
                "background with crisp edges and clean artistic internal cutout details connected by sturdy bridges. "
                "Completely remove the background. NO grayscale, NO gradients, NO shadows, NO sketchy textures, "
                "NO background clutter."
                + extra_clause
            ),
        ),
    ]

    results: list[tuple[str, Image.Image]] = []

    for label, prompt in prompt_variants:
        response = client.models.generate_content(
            model=model_name,
            contents=[rgb_source, prompt],
            config=types.GenerateContentConfig(
                response_modalities=["IMAGE"],
            ),
        )

        generated_img: Optional[Image.Image] = None
        candidates = getattr(response, "candidates", None) or []
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                inline_data = getattr(part, "inline_data", None)
                if inline_data and getattr(inline_data, "data", None):
                    generated_img = Image.open(io.BytesIO(inline_data.data)).convert("RGB")
                    break
            if generated_img is not None:
                break

        if generated_img is None:
            raise RuntimeError(
                f"Gemini '{label}' için görsel döndürmedi. Farklı bir model seçmeyi veya tekrar denemeyi deneyin."
            )

        results.append((label, generated_img))

    return results


def render_package_result(result: PackageResult, download_key: str) -> None:
    """Üretilen 4 formatlı paketin özetini, önizlemesini ve ZIP indirme butonunu gösterir."""
    if result.saved_to_disk:
        st.success(f"Sipariş paketi hazırlandı: `{result.order_dir}`")
    else:
        st.success(f"Sipariş paketi bulutta hazırlandı (`{result.zip_path.name}`). Aşağıdaki butonla ZIP olarak indirebilirsiniz.")

    def _kb(file_path: Path) -> float:
        if file_path.name in result.file_sizes:
            return result.file_sizes[file_path.name] / 1024
        if file_path.is_file():
            return file_path.stat().st_size / 1024
        return 0.0

    col_info, col_preview = st.columns([1.15, 1])

    with col_info:
        st.markdown("#### Oluşturulan Dosyalar")
        st.markdown(
            f"- **Temiz SVG:** `{result.svg_path.name}` ({_kb(result.svg_path):.1f} KB)\n"
            f"- **Lazer DXF:** `{result.dxf_path.name}` ({_kb(result.dxf_path):.1f} KB)\n"
            f"- **300 DPI Şeffaf PNG:** `{result.png_path.name}` ({_kb(result.png_path):.1f} KB)\n"
            f"- **Beyaz Arka Planlı JPG:** `{result.jpg_path.name}` ({_kb(result.jpg_path):.1f} KB)"
        )
        dxf_color_note = (
            f" | DXF Rengi: **Kırmızı — ACI 1 (RGB 255,0,0)** ({result.dxf_red_entities} kesim yolu)"
            if result.dxf_red_entities > 0
            else ""
        )
        st.info(
            f"SVG Temizlik & Kaynak (Weld) Raporu: **{result.clean_stats.paths_before_weld}** yol birleştirilerek "
            f"tek katmanlı **{result.clean_stats.kept_paths}** birleşik siyah kesim yoluna (`<path>`) dönüştürüldü "
            f"(**{result.clean_stats.final_group_count}** grup kaldı, **{result.clean_stats.removed_white}** beyaz/beyaza yakın arka plan temizlendi) "
            f"| DXF Motoru: **{result.dxf_engine}**{dxf_color_note}."
        )
        st.download_button(
            label="📦 ZIP İndir (SVG + DXF + PNG + JPG)",
            data=result.zip_bytes,
            file_name=result.zip_path.name,
            mime="application/zip",
            type="primary",
            width="stretch",
            key=download_key,
        )

    with col_preview:
        st.markdown("#### Son Çıktı Önizlemesi (JPG)")
        if result.jpg_bytes:
            st.image(result.jpg_bytes, width="stretch")
        elif result.jpg_path.is_file():
            st.image(str(result.jpg_path), width="stretch")


# ==============================================================================
# Streamlit Arayüzü
# ==============================================================================
def main() -> None:
    st.set_page_config(
        page_title="Etsy Lazer Ofis",
        page_icon="✂️",
        layout="wide",
    )

    password_protected = require_app_password()

    st.title("✂️ Etsy Lazer Ofis — Dijital Çizim Üretim Sistemi")
    st.caption(
        "Siyah-beyaz çizimleri veya müşteri fotoğraflarını tek tıkla temiz SVG, lazer DXF, "
        "300 DPI şeffaf PNG ve beyaz arka planlı JPG paketine dönüştürün."
    )

    inkscape_exe = find_inkscape_path()
    cloud_mode = should_use_temp_storage()

    # --- Sol Kenar Çubuğu ---
    with st.sidebar:
        st.header("⚙️ Ayarlar")

        if password_protected:
            if st.button("🔒 Çıkış Yap", width="stretch"):
                st.session_state["authenticated"] = False
                st.rerun()
            st.divider()

        default_api_key = get_secret("GEMINI_API_KEY", "") or os.getenv("GEMINI_API_KEY", "").strip()
        api_key = st.text_input(
            "Gemini API Anahtarı (Sekme 2 için)",
            value=default_api_key,
            type="password",
            placeholder="AIza...",
            help=(
                "Sekme 1 API anahtarı gerektirmez. Sekme 2 için anahtarınızı buraya yazabilir, "
                "yerelde .env dosyasına veya bulutta Streamlit Secrets içine GEMINI_API_KEY olarak kaydedebilirsiniz."
            ),
        )

        if not cloud_mode:
            if st.button("💾 Anahtarı .env Dosyasına Kaydet", width="stretch"):
                if api_key.strip():
                    try:
                        if not ENV_PATH.exists():
                            ENV_PATH.write_text("", encoding="utf-8")
                        set_key(str(ENV_PATH), "GEMINI_API_KEY", api_key.strip())
                        os.environ["GEMINI_API_KEY"] = api_key.strip()
                        st.success("API anahtarı .env dosyasına kaydedildi.")
                    except OSError:
                        st.warning(
                            "Bu ortamda .env dosyasına yazılamıyor. Anahtarınızı Streamlit Cloud Secrets "
                            "üzerinden `GEMINI_API_KEY` olarak tanımlayabilirsiniz."
                        )
                else:
                    st.warning("Önce geçerli bir API anahtarı girin.")

        st.divider()

        with st.expander("🔧 Gelişmiş Ayarlar", expanded=False):
            gemini_model = st.selectbox(
                "Gemini Görsel Modeli",
                options=DEFAULT_GEMINI_MODELS,
                index=0,
                help="Varsayılan olarak gemini-2.5-flash-image kullanılır.",
            )
            logo_fine_detail = st.checkbox(
                "Logo / İnce Detay Modu (3x büyütme + filter_speckle=0)",
                value=True,
                help=(
                    "PNG/JPG çizimleri vektörleştirmeden önce 3x büyütür ve nokta silmeyi (filter_speckle=0) kapatır. "
                    "Küçük harf, nokta ve kesme işareti gibi ince detayları kesinlikle korur."
                ),
            )
            dxf_red_lines = st.checkbox(
                "DXF çizgilerini Kırmızı yap (RGB 255,0,0 - Lazer Kesim)",
                value=False,
                help=(
                    "Seçili olduğunda üretilen DXF dosyasındaki tüm çizgi ve kesim yollarının rengi "
                    "AutoCAD Color Index 1 (RGB 255,0,0 - Kırmızı) olarak ayarlanır."
                ),
            )
            apply_threshold = st.checkbox(
                "Siyah-beyaz kontrast netleştirme",
                value=True,
                help="Vektörleştirme öncesi hafif gri tonları saf siyah veya saf beyaza yuvarlar.",
            )
            threshold_value = st.slider(
                "Siyah/Beyaz Eşik Değeri",
                min_value=80,
                max_value=230,
                value=160,
                disabled=not apply_threshold,
            )
            filter_speckle = st.slider(
                "Küçük Nokta Temizleme (Speckle)",
                min_value=0,
                max_value=20,
                value=0 if logo_fine_detail else 4,
                disabled=logo_fine_detail,
                help="Logo / İnce Detay Modu açıkken otomatik olarak 0 uygulanır ve ince detaylar korunur.",
            )

        st.divider()
        st.subheader("🖥️ Sistem Durumu")
        if inkscape_exe:
            st.success("Inkscape hazır")
            st.caption(f"Yol: `{inkscape_exe}`")
        else:
            st.error("Inkscape bulunamadı!")
            st.caption(
                "Windows: `C:\\Program Files\\Inkscape\\bin\\inkscape.exe` | "
                "Streamlit Cloud: `packages.txt` içinde `inkscape` bulunmalıdır."
            )

        if cloud_mode:
            st.caption("Çalışma modu: Bulut / Geçici Klasör (`tempfile` → ZIP İndir)")
        else:
            st.caption(f"Çalışma modu: Yerel (`{OUTPUT_ROOT}`)")

    if not inkscape_exe:
        st.error(
            "Inkscape bulunamadığı için DXF ve 300 DPI PNG üretilemiyor. "
            "Inkscape kuruluysa `INKSCAPE_PATH` ortam değişkenini ayarlayabilirsiniz."
        )
        st.stop()

    # --- Ana Sekmeler ---
    tab1, tab2 = st.tabs(
        [
            "📐 1. Çizimden 4 Format Hazırla (API Gerektirmez)",
            "✨ 2. Ham Fotoğraftan Çizim Üret + Paketle",
        ]
    )

    # ==========================================================================
    # SEKME 1: Siyah-Beyaz Çizim veya Ham SVG'den 4 Format Hazırla
    # ==========================================================================
    with tab1:
        st.subheader("Siyah-Beyaz Çizim veya Ham SVG'den 4 Format Hazırla")
        st.write(
            "Sipariş adını yazın; siyah-beyaz PNG/JPG çiziminizi **veya doğrudan ham SVG dosyanızı** "
            "(örn. Vectorizer.ai çıktısı) sürükleyip bırakın. Ham SVG yüklenirse VTracer adımı otomatik atlanır; "
            "temizleme, Inkscape Kaynak (Weld — tek `<path>`) ve 4 format + ZIP paketleme doğrudan uygulanır."
        )

        col_t1_left, col_t1_right = st.columns([1.2, 1])
        with col_t1_left:
            order_name_t1 = st.text_input(
                "Sipariş Adı",
                placeholder="Örn: kedi_duvar_susu_01",
                key="order_name_t1",
            )
            uploaded_bw = st.file_uploader(
                "Siyah-Beyaz Çizim (PNG, JPG, WEBP, AVIF, HEIC, JFIF...) veya Ham SVG Yükleyin",
                help="SVG veya herhangi bir görsel formatını (uzantısız Gemini indirmeleri dahil) yükleyebilirsiniz.",
                key="uploader_bw",
            )
            t1_valid, is_uploaded_svg, t1_err, t1_clean_png_bytes = validate_uploaded_file(
                uploaded_bw,
                allow_svg=True,
            )
            if t1_err:
                st.error(t1_err)
            elif is_uploaded_svg:
                st.info(
                    "Ham SVG algılandı: VTracer adımı atlanacak; doğrudan beyaz alan/kontür temizliği, "
                    "Inkscape Kaynak (Weld) ve 4 format paketleme uygulanacak."
                )
            run_t1 = st.button(
                "🚀 4 Formatı Hazırla ve ZIP Oluştur",
                type="primary",
                width="stretch",
                disabled=(not t1_valid),
                key="btn_run_t1",
            )

        with col_t1_right:
            if uploaded_bw is not None and t1_valid:
                st.markdown("#### Yüklenen Dosya")
                if is_uploaded_svg:
                    try:
                        svg_preview_text = uploaded_bw.getvalue().decode("utf-8", errors="replace")
                        st.image(svg_preview_text, width="stretch")
                    except Exception:
                        st.caption(f"SVG dosyası yüklendi: `{uploaded_bw.name}`")
                elif t1_clean_png_bytes:
                    st.image(t1_clean_png_bytes, width="stretch")

        if run_t1 and uploaded_bw is not None and t1_valid:
            effective_name = order_name_t1.strip() or Path(uploaded_bw.name).stem
            try:
                if is_uploaded_svg:
                    with st.spinner("Ham SVG temizleniyor, Inkscape Kaynak (Weld) ve 4 format paketleme yapılıyor..."):
                        result_t1 = export_raw_svg_bytes_and_zip(
                            svg_bytes=uploaded_bw.getvalue(),
                            order_name=effective_name,
                            inkscape_exe=inkscape_exe,
                            dxf_red_lines=dxf_red_lines,
                        )
                else:
                    with st.spinner("Vektörizasyon, SVG temizleme, Kaynak (Weld) ve 4 format paketleme yapılıyor..."):
                        img = Image.open(io.BytesIO(t1_clean_png_bytes))
                        result_t1 = export_four_formats_and_zip(
                            input_image=img,
                            order_name=effective_name,
                            inkscape_exe=inkscape_exe,
                            filter_speckle=filter_speckle,
                            apply_threshold=apply_threshold,
                            threshold_value=threshold_value,
                            logo_fine_detail=logo_fine_detail,
                            dxf_red_lines=dxf_red_lines,
                        )
                st.session_state["last_result_t1"] = result_t1
            except Exception as exc:
                st.error(f"İşlem sırasında bir hata oluştu: {exc}")

        if "last_result_t1" in st.session_state:
            st.divider()
            render_package_result(st.session_state["last_result_t1"], download_key="dl_zip_t1")

    # ==========================================================================
    # SEKME 2: Ham Fotoğraftan Çizim Üret + Paketle
    # ==========================================================================
    with tab2:
        st.subheader("Ham Fotoğraftan Lazer Kesim Çizimi Üret + Paketle")
        st.write(
            "Müşterinin gönderdiği ham fotoğrafı veya logoyu yükleyin. "
            "Gemini yapay zeka lazer kesime uygun 2 siyah-beyaz alternatif üretsin; beğendiğinizi seçip 4 formatta paketleyin."
        )

        if not api_key.strip():
            st.warning(
                "Bu sekmeyi kullanmak için sol kenar çubuğundaki **Gemini API Anahtarı** alanına anahtarınızı girin "
                "(veya proje klasöründeki `.env` dosyasına `GEMINI_API_KEY=...` olarak kaydedin)."
            )

        col_t2_left, col_t2_right = st.columns([1.2, 1])
        with col_t2_left:
            order_name_t2 = st.text_input(
                "Sipariş Adı",
                placeholder="Örn: ahmet_kopek_portresi",
                key="order_name_t2",
            )
            uploaded_photo = st.file_uploader(
                "Müşteri Fotoğrafı veya Logosu Yükleyin (PNG, JPG, WEBP, AVIF, HEIC, JFIF...)",
                help="Telefon veya Gemini'den indirilen tüm görsel formatlarını (uzantısız dosyalar dahil) yükleyebilirsiniz.",
                key="uploader_photo",
            )
            t2_valid, _, t2_err, t2_clean_png_bytes = validate_uploaded_file(
                uploaded_photo,
                allow_svg=False,
            )
            if t2_err:
                st.error(t2_err)
            extra_note = st.text_input(
                "İsteğe Bağlı Çizim Notu",
                placeholder="Örn: Sadece kafa silueti olsun, arka plan tamamen temizlensin",
                key="extra_note_t2",
            )
            generate_btn = st.button(
                "✨ 2 Lazer Kesim Çizimi Üret",
                type="primary",
                width="stretch",
                disabled=(not t2_valid or not api_key.strip()),
                key="btn_gen_t2",
            )

        with col_t2_right:
            if uploaded_photo is not None and t2_valid and t2_clean_png_bytes:
                st.markdown("#### Yüklenen Ham Fotoğraf / Logo")
                st.image(t2_clean_png_bytes, width="stretch")

        if generate_btn and uploaded_photo is not None and t2_valid and t2_clean_png_bytes and api_key.strip():
            try:
                with st.spinner("Gemini ile 2 adet siyah-beyaz lazer kesim çizimi üretiliyor... (20-40 sn sürebilir)"):
                    src_img = Image.open(io.BytesIO(t2_clean_png_bytes))
                    alternatives = generate_laser_drawings_with_gemini(
                        api_key=api_key,
                        source_image=src_img,
                        model_name=gemini_model,
                        extra_note=extra_note,
                    )
                st.session_state["gemini_alternatives"] = alternatives
                st.session_state["gemini_default_name"] = order_name_t2.strip() or Path(uploaded_photo.name).stem
                st.session_state.pop("last_result_t2", None)
                st.success("2 çizim alternatifi üretildi! Beğendiğinizi seçip paketleyebilirsiniz.")
            except Exception as exc:
                st.error(f"Gemini çizim üretimi başarısız oldu: {exc}")

        if "gemini_alternatives" in st.session_state:
            st.divider()
            st.markdown("#### Üretilen Çizim Alternatifleri")
            alternatives: list[tuple[str, Image.Image]] = st.session_state["gemini_alternatives"]
            cols = st.columns(2)

            for idx, (label, alt_img) in enumerate(alternatives):
                with cols[idx]:
                    st.markdown(f"**{label}**")
                    st.image(alt_img, width="stretch")
                    if st.button(
                        f"📦 Bu Çizimi Seç ve 4 Format Paketle ({idx + 1})",
                        type="primary",
                        width="stretch",
                        key=f"select_alt_{idx}",
                    ):
                        effective_name_t2 = (
                            order_name_t2.strip()
                            or st.session_state.get("gemini_default_name", "siparis")
                        )
                        try:
                            with st.spinner("Seçilen çizim temizleniyor ve 4 formatta paketleniyor..."):
                                result_t2 = export_four_formats_and_zip(
                                    input_image=alt_img,
                                    order_name=effective_name_t2,
                                    inkscape_exe=inkscape_exe,
                                    filter_speckle=filter_speckle,
                                    apply_threshold=apply_threshold,
                                    threshold_value=threshold_value,
                                    logo_fine_detail=logo_fine_detail,
                                    dxf_red_lines=dxf_red_lines,
                                )
                            st.session_state["last_result_t2"] = result_t2
                        except Exception as exc:
                            st.error(f"Paketleme sırasında hata oluştu: {exc}")

        if "last_result_t2" in st.session_state:
            st.divider()
            render_package_result(st.session_state["last_result_t2"], download_key="dl_zip_t2")


if __name__ == "__main__":
    main()
