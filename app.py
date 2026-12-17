"""LCSC Part Importer & Integrator for Altium Designer (.IntLib / .LibPkg).

Styled after Altium Designer's "Altium Dark Gray" UI theme (Properties,
Manufacturer Part Search, and Footprint 3D/2D Preview panels).
"""

from __future__ import annotations

import ctypes
import io
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

import customtkinter as ctk
import requests
from PIL import Image, ImageTk

from altium_builder import (
    BuildResult,
    Model3DMetrics,
    build_intlib,
    build_preview_symbol,
    inspect_step_metrics,
    suggested_intlib_filename,
)
from celestial_symbols import (
    CELESTIAL_TEMPLATES,
    TEMPLATES_BY_LABEL,
    CelestialCatalogEntry,
    CelestialTemplate,
    PinMappingResult,
    get_catalog_categories,
    get_celestial_cache_path,
    load_celestial_catalog_index,
    load_celestial_symbol,
    make_dynamic_template,
    prune_celestial_cache,
    resolve_pin_mapping,
    search_celestial_catalog,
    suggest_celestial_template,
)
from easyeda_parser import parse_easyeda_footprint
from integrator import (
    IntegrateResult,
    IntLibFileInfo,
    inspect_intlib,
    integrate_intlibs,
    sanitize_library_name,
)
from lcsc_api import (
    ComponentBundle,
    FetchCancelledError,
    SearchHit,
    SearchPageResult,
    extract_easyeda_uuid,
    extract_lcsc_id,
    fetch_component,
    fetch_user_component,
    search_lcsc_keyword,
    search_user_contributed,
)
from step_attacher import (
    AttachStepResult,
    IntLibFootprintSummary,
    attach_step_to_intlib,
    inspect_intlib_for_3d,
)
from symbol_preview import render_symbol_preview
from viewer3d import (
    PreviewAsset,
    compute_rotated_mesh_bounds_mm,
    load_preview_from_intlib,
    preview_asset_from_parsed_footprint,
    render_2d_footprint_preview,
    render_3d_preview,
    render_3d_with_footprint,
    tessellate_step_raw_mm,
    tessellate_step_to_mesh,
)

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
DEFAULT_OUTPUT_DIR = APP_DIR / "output"
ICON_ICO_PATH = APP_DIR / "assets" / "app_icon_v3.ico"
ICON_PNG_PATH = APP_DIR / "assets" / "app_icon_v3.png"

# Detach Windows taskbar identity from pythonw.exe so our custom icon appears on the taskbar,
# and suppress flashing Command Prompt windows from background helpers (e.g. wn-geometer STEP worker).
if sys.platform == "win32":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LCSC.Altium.PartImporter.3")
    except Exception:
        pass

    _orig_popen = subprocess.Popen

    class _NoWindowPopen(_orig_popen):
        def __init__(self, *args, **kwargs):
            cmd0 = ""
            if args:
                first = args[0]
                cmd0 = (
                    first[0] if isinstance(first, (list, tuple)) and first else str(first)
                ).lower()
            if "explorer" not in cmd0:
                kwargs["creationflags"] = (
                    kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
                )
            super().__init__(*args, **kwargs)

    subprocess.Popen = _NoWindowPopen  # type: ignore[misc]

# Altium Designer 26 "Altium Dark Gray" UI Theme Palette (pixel-matched neutral charcoal)
BG_TITLEBAR = "#474747"
BG_MENUBAR = "#393939"
BG_MENUBAR_ACTIVE = "#4E4E4E"
BG_MENUBAR_HOVER = "#4A4A4A"
BG_WINDOW = "#333333"
BG_PANEL = "#3B3B3B"
BG_HEADER = "#4A4A4A"
BG_STATUSBAR = "#404040"
BG_INPUT = "#2E2E2E"
BG_ROW_ALT = "#353535"
BG_BTN = "#4A4A4A"
BG_BTN_HOVER = "#5A5A5A"
BG_BTN_DISABLED = "#454545"

BORDER_PANEL = "#525252"
BORDER_INPUT = "#585858"

TEXT_PRIMARY = "#EAEAEA"
TEXT_SECONDARY = "#B4B4B4"
TEXT_MUTED = "#888888"

ALTIUM_BLUE = "#007ACC"
ALTIUM_BLUE_HOVER = "#1C97EA"
ALTIUM_GOLD = "#D4A359"

STATUS_OK = "#4EC978"
STATUS_WARN = "#E5A93C"
STATUS_ERR = "#E05A5A"

FONT_UI = "Segoe UI"
FONT_MONO = "Consolas"


def _load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "output_dir": str(DEFAULT_OUTPUT_DIR),
        "integrate_output_dir": str(DEFAULT_OUTPUT_DIR),
        "datasheet_dir": str(DEFAULT_OUTPUT_DIR / "Datasheets"),
        "auto_clipboard": True,
        "save_sources": False,
        "save_datasheet": False,
        "altium_native_style": True,
        "auto_celestial": True,
        "preview_pane_width": 295,
        "sym_card_width": 244,
        "comp_panel_height": 240,
        "int_src_height": 230,
    }


def _save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        pass


class AltiumPreviewPane(ctk.CTkFrame):
    """Altium-style collapsible 3D STEP / 2D Footprint preview pane."""

    def __init__(self, master: ctk.CTkBaseClass, on_hide) -> None:
        super().__init__(
            master,
            fg_color=BG_PANEL,
            corner_radius=0,
            border_width=0,
            width=285,
        )
        self.grid_propagate(False)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._on_hide = on_hide
        self._asset: PreviewAsset | None = None
        self._mode = "3D"  # "3D" or "2D"
        self._yaw = -38.0
        self._pitch = 32.0
        self._zoom = 1.0
        self._drag_last: tuple[int, int] | None = None
        self._photo_ref: ImageTk.PhotoImage | None = None
        self._hq_after_id: str | None = None
        self._drag_after_id: str | None = None
        self._resize_after_id: str | None = None
        self._last_canvas_size: tuple[int, int] = (0, 0)
        self._loading = False

        # Header strip (clean Altium Dark Gray panel header: "FOOTPRINT  •  <name>  |  Hide")
        hdr = ctk.CTkFrame(self, fg_color=BG_HEADER, corner_radius=0, height=24)
        hdr.grid(row=0, column=0, sticky="ew")
        hdr.grid_propagate(False)
        hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            hdr,
            text="FOOTPRINT",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
            padx=8,
        ).grid(row=0, column=0, sticky="ns")

        self.hdr_name = ctk.CTkLabel(
            hdr,
            text="—",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.hdr_name.grid(row=0, column=1, padx=(2, 6), sticky="ew")

        hide_btn = ctk.CTkButton(
            hdr,
            text="Hide",
            width=38,
            height=18,
            corner_radius=2,
            fg_color=BG_BTN,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=9, weight="bold"),
            command=self._on_hide,
        )
        hide_btn.grid(row=0, column=2, padx=(0, 4), pady=3)

        # Canvas viewport
        self.canvas_host = ctk.CTkFrame(self, fg_color="#F7F7F7", corner_radius=0, border_width=1, border_color=BORDER_PANEL)
        self.canvas_host.grid(row=1, column=0, padx=6, pady=(6, 4), sticky="nsew")
        self.canvas_host.grid_columnconfigure(0, weight=1)
        self.canvas_host.grid_rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(
            self.canvas_host,
            bg="#F7F7F7",
            highlightthickness=0,
            bd=0,
            cursor="fleur",
        )
        self.canvas.grid(row=0, column=0, sticky="nsew")

        # Floating bottom-left 2D / 3D toggle button (matching top-right preview control)
        self.mode_btn = ctk.CTkButton(
            self.canvas_host,
            text="2D",
            width=34,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color="#8C99AD",
            fg_color="#FFFFFF",
            hover_color="#E8EEF7",
            text_color="#232325",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=self._toggle_mode,
        )
        self.mode_btn.place(relx=0.0, rely=1.0, x=6, y=-6, anchor="sw")

        # Footer info
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=2, column=0, padx=6, pady=(0, 6), sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        self.lbl_fp = ctk.CTkLabel(
            footer,
            text="Select an export to preview",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_fp.grid(row=0, column=0, sticky="ew")

        self.lbl_dims = ctk.CTkLabel(
            footer,
            text="Drag to rotate  •  Scroll to zoom  •  Dbl-click reset",
            font=ctk.CTkFont(family=FONT_UI, size=9),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.lbl_dims.grid(row=1, column=0, sticky="ew")

        # Mouse bindings
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", self._on_reset_view)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

    def _on_canvas_configure(self, event) -> None:
        size = (int(event.width), int(event.height))
        if size == self._last_canvas_size or size[0] < 20 or size[1] < 20:
            return
        self._last_canvas_size = size
        if self._asset is None:
            return
        if self._resize_after_id is not None:
            try:
                self.after_cancel(self._resize_after_id)
            except Exception:
                pass
        self._resize_after_id = self.after(60, self._run_resize_render)

    def _run_resize_render(self) -> None:
        self._resize_after_id = None
        if self._asset is not None:
            self._render(hq=True)

    def show_loading(self, label: str) -> None:
        self._loading = True
        self._asset = None
        self.hdr_name.configure(text=label[:22])
        self.lbl_fp.configure(text=label)
        self.lbl_dims.configure(text="Loading 3D STEP mesh...")
        self.canvas.configure(bg="#F7F7F7")
        self.canvas.delete("all")
        w = max(self.canvas.winfo_width(), 200)
        h = max(self.canvas.winfo_height(), 140)
        self.canvas.create_text(
            w // 2,
            h // 2,
            text="Loading 3D model...",
            fill="#66666C",
            font=(FONT_UI, 10),
        )

    def show_error(self, msg: str) -> None:
        self._loading = False
        self.canvas.delete("all")
        w = max(self.canvas.winfo_width(), 200)
        h = max(self.canvas.winfo_height(), 140)
        self.canvas.create_text(
            w // 2,
            h // 2,
            text=msg,
            fill=STATUS_ERR,
            font=(FONT_UI, 9),
            width=w - 24,
        )

    def set_asset(self, asset: PreviewAsset) -> None:
        self._loading = False
        self._asset = asset
        self._yaw = -38.0
        self._pitch = 32.0
        self._zoom = 1.0
        self._mode = "3D" if asset.mesh_3d is not None else "2D"
        self._sync_mode_button()

        short_fp = asset.footprint_name
        if len(short_fp) > 22:
            short_fp = short_fp[:20] + "..."
        self.hdr_name.configure(text=short_fp)
        self.lbl_fp.configure(text=asset.footprint_name)
        self._update_footer_subtitle()
        self._render(hq=True)

    def _update_footer_subtitle(self) -> None:
        if self._asset is None:
            return
        if self._mode == "3D" and self._asset.mesh_3d is not None:
            sx, sy, sz = self._asset.mesh_3d.size_mm
            self.lbl_dims.configure(
                text=f"{sx:.2f} × {sy:.2f} × {sz:.2f} mm  •  Drag: Rotate  •  Scroll: Zoom"
            )
        else:
            n_pads = len(self._asset.pads_2d)
            suffix = "  •  No 3D STEP" if self._asset.mesh_3d is None else ""
            self.lbl_dims.configure(
                text=f"{n_pads} Pads{suffix}  •  Scroll: Zoom  •  Dbl-click: Reset"
            )

    def _sync_mode_button(self) -> None:
        if self._mode == "3D":
            # Button shows the mode you can switch TO (just like Altium's "2D" button while in 3D view!)
            self.mode_btn.configure(
                text="2D",
                fg_color="#FFFFFF",
                hover_color="#E8EEF7",
                text_color="#232325",
                border_color="#8C99AD",
            )
        else:
            self.mode_btn.configure(
                text="3D",
                fg_color=BG_BTN,
                hover_color=ALTIUM_BLUE,
                text_color=TEXT_PRIMARY,
                border_color=BORDER_INPUT,
            )

    def _toggle_mode(self) -> None:
        if self._asset is None:
            return
        if self._mode == "3D":
            self._mode = "2D"
        else:
            if self._asset.mesh_3d is not None:
                self._mode = "3D"
            else:
                return
        self._sync_mode_button()
        self._update_footer_subtitle()
        self._render(hq=True)

    def _on_press(self, event) -> None:
        self._drag_last = (event.x, event.y)

    def _on_drag(self, event) -> None:
        if self._asset is None or self._mode != "3D" or self._drag_last is None:
            return
        dx = event.x - self._drag_last[0]
        dy = event.y - self._drag_last[1]
        self._drag_last = (event.x, event.y)
        self._yaw = (self._yaw + dx * 0.75) % 360.0
        self._pitch = max(-85.0, min(85.0, self._pitch + dy * 0.65))
        # Cap interactive 3D rotation to ~60fps so high-DPI/1000Hz mice never queue lag
        if self._drag_after_id is None:
            self._drag_after_id = self.after(16, self._run_drag_render)

    def _run_drag_render(self) -> None:
        self._drag_after_id = None
        if self._asset is not None and self._mode == "3D":
            self._render(hq=False)

    def _on_release(self, _event) -> None:
        self._drag_last = None
        if self._asset is not None and self._mode == "3D":
            if self._hq_after_id:
                self.after_cancel(self._hq_after_id)
            self._hq_after_id = self.after(90, lambda: self._render(hq=True))

    def _on_reset_view(self, _event) -> None:
        self._yaw = -38.0
        self._pitch = 32.0
        self._zoom = 1.0
        self._render(hq=True)

    def _on_wheel(self, event) -> None:
        if self._asset is None:
            return
        factor = 1.12 if event.delta > 0 else 0.89
        self._zoom = max(0.35, min(3.5, self._zoom * factor))
        self._render(hq=True)

    def _render(self, *, hq: bool = True) -> None:
        if self._loading or self._asset is None:
            return
        w = self.canvas.winfo_width()
        h = self.canvas.winfo_height()
        if w < 40 or h < 40:
            return

        if self._mode == "3D" and self._asset.mesh_3d is not None:
            self.canvas.configure(bg="#F7F7F7")
            self.canvas_host.configure(fg_color="#F7F7F7")
            img = render_3d_preview(
                self._asset.mesh_3d,
                w,
                h,
                yaw_deg=self._yaw,
                pitch_deg=self._pitch,
                zoom=self._zoom,
                bg_rgb=(247, 247, 247),
                supersample=2 if hq else 1,
            )
        else:
            self.canvas.configure(bg="#000000")
            self.canvas_host.configure(fg_color="#000000")
            img = render_2d_footprint_preview(
                self._asset,
                w,
                h,
                zoom=self._zoom,
            )

        self._photo_ref = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo_ref)


class LcscToIntLibApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("LCSC Part Importer — Altium Designer")
        self.geometry("1000x730")
        self.minsize(880, 650)
        self.configure(fg_color=BG_WINDOW)
        self._apply_window_icon()
        # CustomTkinter overrides iconbitmap ~200ms after init; re-apply cleanly
        self.after(250, self._apply_window_icon)

        self.cfg = _load_config()
        self.output_dir = Path(self.cfg.get("output_dir") or DEFAULT_OUTPUT_DIR)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.datasheet_dir = Path(
            self.cfg.get("datasheet_dir") or (self.output_dir / "Datasheets")
        )
        self.integrate_output_dir = Path(
            self.cfg.get("integrate_output_dir") or self.output_dir
        )
        self.integrate_output_dir.mkdir(parents=True, exist_ok=True)

        self.current_bundle: ComponentBundle | None = None
        self.current_metrics: Model3DMetrics | None = None
        self.current_thumb_ctk: ctk.CTkImage | None = None
        self.current_parsed_sym = None
        self.current_parsed_fp = None
        self.current_easyeda_sym = None
        self.current_celestial_sym = None
        self._symbol_source: str = "easyeda"  # "easyeda" | "celestial"
        self._selected_celestial_tpl: CelestialTemplate | None = None
        self._current_pin_map: PinMappingResult | None = None
        self._sym_preview_ctk: ctk.CTkImage | None = None
        self._sym_fetch_seq = 0
        self._fetch_seq = 0
        self._active_cancel_event: threading.Event | None = None
        self._active_http_session: requests.Session | None = None
        self._is_fetching = False
        self._closing = False
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._preview_pane_width = max(190, min(540, int(self.cfg.get("preview_pane_width", 295))))
        self._sym_card_width = max(224, min(420, int(self.cfg.get("sym_card_width", 244))))
        self._comp_panel_height = max(232, min(380, int(self.cfg.get("comp_panel_height", 240))))
        self._int_src_height = max(140, min(420, int(self.cfg.get("int_src_height", 230))))
        self._hits_table_height = max(96, min(340, int(self.cfg.get("hits_table_height", 150))))
        self._source_popup: tk.Toplevel | None = None
        self._hits_hover_iid: str | None = None
        self._tree_select_after_id: str | None = None
        self._scroll_sync_after_id: str | None = None
        self._last_scroll_metrics: tuple[int, int, int] = (0, 0, 0)
        self._sym_resize_after_id: str | None = None
        self._catalog_entries: list[CelestialCatalogEntry] | None = None
        self.is_busy = False
        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self._last_clipboard_raw = ""
        self._last_auto_lcsc = ""
        self._history_count = 0
        self._preview_visible = False
        self._preview_current_path: Path | None = None
        self._sym_box_3d_mode = False
        self._sym_box_3d_mesh = None
        self._sym_box_3d_photo: ImageTk.PhotoImage | None = None
        self._sym_box_3d_yaw = -38.0
        self._sym_box_3d_pitch = 32.0
        self._sym_box_3d_zoom = 1.0
        self._sym_box_3d_drag_last: tuple[int, int] | None = None
        self._sym_box_3d_drag_after: str | None = None
        self._sym_box_3d_hq_after: str | None = None
        self._sym_box_3d_seq = 0
        self._sym_extra_width_mils: float = 0.0
        self._sym_extra_height_mils: float = 0.0
        self._active_tab = "search"

        # Integrate tab state
        self._integrate_items: list[IntLibFileInfo] = []
        self._integrate_log_count = 0

        # Attach 3D tab state
        self._a3d_intlib_path: Path | None = None
        self._a3d_step_path: Path | None = None
        self._a3d_output_path: Path | None = None
        self._a3d_footprints: list[IntLibFootprintSummary] = []
        self._a3d_selected_fp: IntLibFootprintSummary | None = None
        self._a3d_raw_mesh = None
        self._a3d_photo: ImageTk.PhotoImage | None = None
        self._a3d_yaw = -38.0
        self._a3d_pitch = 32.0
        self._a3d_zoom = 1.0
        self._a3d_zoom_target = 1.0
        self._a3d_pan_x = 0.0
        self._a3d_pan_y = 0.0
        self._a3d_drag_last: tuple[int, int] | None = None
        self._a3d_pan_last: tuple[int, int] | None = None
        self._a3d_drag_after: str | None = None
        self._a3d_hq_after: str | None = None
        self._a3d_zoom_anim_after: str | None = None
        self._a3d_resize_after: str | None = None
        self._a3d_canvas_img_id: int | None = None

        self._init_ttk_styles()
        self._build_ui()
        self._sync_preview_card_mode()
        self._switch_tab("search")
        self._init_clipboard_baseline()
        self.after(25, self._pump_ui_queue)
        self.after(650, self._poll_clipboard)
        threading.Thread(target=prune_celestial_cache, daemon=True).start()

    def _init_ttk_styles(self) -> None:
        """Configure all Altium Dark Gray ttk widget styles once at startup."""
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.layout("Altium.Treeview", [("Altium.Treeview.treearea", {"sticky": "nswe"})])
        style.configure(
            "Altium.Treeview",
            background=BG_INPUT,
            fieldbackground=BG_INPUT,
            foreground=TEXT_PRIMARY,
            bordercolor=BG_INPUT,
            lightcolor=BG_INPUT,
            darkcolor=BG_INPUT,
            borderwidth=0,
            relief="flat",
            rowheight=23,
            font=(FONT_UI, 9),
        )
        style.map(
            "Altium.Treeview",
            background=[("selected", ALTIUM_BLUE)],
            foreground=[("selected", "#FFFFFF")],
        )
        style.configure(
            "Altium.Treeview.Heading",
            background=BG_HEADER,
            foreground="#FFFFFF",
            bordercolor=BG_PANEL,
            lightcolor=BG_HEADER,
            darkcolor=BG_PANEL,
            borderwidth=0,
            relief="flat",
            font=(FONT_UI, 9, "bold"),
        )
        style.map(
            "Altium.Treeview.Heading",
            background=[("active", BG_BTN_HOVER)],
        )
        style.configure(
            "Altium.Vertical.TScrollbar",
            background=BG_BTN,
            troughcolor=BG_INPUT,
            bordercolor=BG_INPUT,
            lightcolor=BG_BTN,
            darkcolor=BG_BTN,
            arrowcolor=TEXT_SECONDARY,
            relief="flat",
        )
        style.map(
            "Altium.Vertical.TScrollbar",
            background=[("active", ALTIUM_BLUE)],
        )

    def _apply_window_icon(self) -> None:
        """Apply crisp multi-resolution .ico icon to Windows title bar and taskbar."""
        try:
            if ICON_ICO_PATH.exists():
                ico_str = str(ICON_ICO_PATH)
                self.iconbitmap(default=ico_str)
                self.wm_iconbitmap(ico_str)

                if sys.platform == "win32":
                    # Explicitly load exact DPI-matched ICON_BIG (taskbar/Alt-Tab)
                    # and ICON_SMALL (title bar) frames from the multi-res .ico so
                    # Windows never downscales a single bitmap blurrily.
                    user32 = ctypes.windll.user32
                    user32.LoadImageW.restype = ctypes.c_void_p
                    user32.LoadImageW.argtypes = [
                        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
                        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                    ]
                    user32.SendMessageW.argtypes = [
                        ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p,
                    ]
                    user32.GetParent.restype = ctypes.c_void_p
                    user32.GetParent.argtypes = [ctypes.c_void_p]

                    IMAGE_ICON = 1
                    LR_LOADFROMFILE = 0x0010
                    WM_SETICON = 0x0080
                    ICON_SMALL = 0
                    ICON_BIG = 1
                    SM_CXICON = 11
                    SM_CYICON = 12
                    SM_CXSMICON = 49
                    SM_CYSMICON = 50

                    big_w = max(48, user32.GetSystemMetrics(SM_CXICON))
                    big_h = max(48, user32.GetSystemMetrics(SM_CYICON))
                    sm_w = max(16, user32.GetSystemMetrics(SM_CXSMICON))
                    sm_h = max(16, user32.GetSystemMetrics(SM_CYSMICON))

                    hicon_big = user32.LoadImageW(None, ico_str, IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE)
                    hicon_sm = user32.LoadImageW(None, ico_str, IMAGE_ICON, sm_w, sm_h, LR_LOADFROMFILE)

                    hwnd_inner = self.winfo_id()
                    hwnd_top = user32.GetParent(hwnd_inner) or hwnd_inner
                    for hwnd in {hwnd_inner, hwnd_top}:
                        if hwnd:
                            if hicon_big:
                                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
                            if hicon_sm:
                                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_sm)
                    self._win_hicons = (hicon_big, hicon_sm)
                    # Match Windows 11 native title bar tone to Altium Designer 26 (#474747)
                    try:
                        dwmapi = ctypes.windll.dwmapi
                        DWMWA_BORDER_COLOR = 34
                        DWMWA_CAPTION_COLOR = 35
                        DWMWA_TEXT_COLOR = 36
                        # COLORREF is 0x00BBGGRR
                        caption_color = ctypes.c_int(0x00474747)
                        text_color = ctypes.c_int(0x00EAEAEA)
                        border_color = ctypes.c_int(0x00525252)
                        if hwnd_top:
                            dwmapi.DwmSetWindowAttribute(
                                hwnd_top, DWMWA_CAPTION_COLOR, ctypes.byref(caption_color), 4
                            )
                            dwmapi.DwmSetWindowAttribute(
                                hwnd_top, DWMWA_TEXT_COLOR, ctypes.byref(text_color), 4
                            )
                            dwmapi.DwmSetWindowAttribute(
                                hwnd_top, DWMWA_BORDER_COLOR, ctypes.byref(border_color), 4
                            )
                    except Exception:
                        pass
                    return

            # Non-Windows fallback: supply multiple sharp resolutions to wm_iconphoto
            if ICON_PNG_PATH.exists():
                base = Image.open(ICON_PNG_PATH).convert("RGBA")
                self._win_icon_photos = [
                    ImageTk.PhotoImage(base.resize((s, s), Image.Resampling.LANCZOS))
                    for s in (256, 64, 48, 32, 24, 16)
                ]
                self.wm_iconphoto(True, *self._win_icon_photos)
        except Exception:
            pass

    def _pump_ui_queue(self) -> None:
        """Drain callbacks posted from background worker threads safely on the Tk main thread."""
        if self._closing:
            return
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    if not self._closing and self.winfo_exists():
                        fn()
                except Exception:
                    pass
        except queue.Empty:
            pass
        finally:
            if not self._closing:
                try:
                    self.after(25, self._pump_ui_queue)
                except Exception:
                    pass

    def _safe_after(self, delay_ms: int, fn) -> None:
        """Schedule a UI callback safely from any thread (never touches Tk from worker threads)."""
        if self._closing:
            return
        if threading.current_thread() is not threading.main_thread():
            if delay_ms <= 0:
                self._ui_queue.put(fn)
            else:
                self._ui_queue.put(lambda d=delay_ms, f=fn: self._safe_after(d, f))
            return

        def _guarded() -> None:
            if self._closing:
                return
            try:
                if self.winfo_exists():
                    fn()
            except Exception:
                pass

        try:
            self.after(delay_ms, _guarded)
        except Exception:
            pass

    def _on_close_window(self) -> None:
        self._closing = True
        try:
            if self._active_cancel_event is not None:
                self._active_cancel_event.set()
            if self._active_http_session is not None:
                self._active_http_session.close()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    def _make_drag_sash(
        self,
        parent: ctk.CTkBaseClass,
        *,
        get_width,
        get_bounds,
        on_commit,
    ) -> tk.Frame:
        """Altium-style draggable vertical splitter with zero-jitter ghost guide bar.

        Instead of re-rendering heavy CustomTkinter canvases on every drag pixel (which
        causes visual tearing), tracks cursor motion at 120 FPS using a crisp Altium-blue
        ghost bar and commits the clamped layout cleanly on mouse release.
        """
        sash = tk.Frame(parent, bg=BG_PANEL, width=5, cursor="sb_h_double_arrow")
        # Crisp 1px inner grip hairline centered inside the 5px hit target
        hairline = tk.Frame(sash, bg=BORDER_PANEL, width=1, cursor="sb_h_double_arrow")
        hairline.place(relx=0.5, rely=0.05, relheight=0.90, anchor="n")

        state: dict = {
            "dragging": False,
            "x_press": 0,
            "start_w": 0,
            "min_w": 220,
            "max_w": 420,
            "target_w": 244,
            "base_sash_x": 0,
            "ghost": None,
        }

        def set_highlight(active: bool, dragging: bool = False) -> None:
            if dragging:
                sash.configure(bg="#2B4B66")
                hairline.configure(bg=ALTIUM_BLUE_HOVER, width=2)
            elif active:
                sash.configure(bg="#263B4D")
                hairline.configure(bg=ALTIUM_BLUE, width=2)
            else:
                sash.configure(bg=BG_PANEL)
                hairline.configure(bg=BORDER_PANEL, width=1)

        def on_enter(_e) -> None:
            if not state["dragging"]:
                set_highlight(True)

        def on_leave(_e) -> None:
            if not state["dragging"]:
                set_highlight(False)

        def on_press(e) -> None:
            min_w, max_w = get_bounds()
            start_w = int(get_width())
            dpi_scale = float(self._get_window_scaling() or 1.0)
            state.update(
                dragging=True,
                x_press=e.x_root,
                start_w=start_w,
                scale=dpi_scale,
                min_w=min_w,
                max_w=max(min_w, max_w),
                target_w=max(min_w, min(max_w, start_w)),
                base_sash_x=sash.winfo_x(),
            )
            set_highlight(True, dragging=True)

            # Create crisp 3px Altium-blue floating guide bar over parent
            ghost = tk.Frame(parent, bg=ALTIUM_BLUE_HOVER, width=3)
            ghost_h = max(40, sash.winfo_height())
            ghost_y = sash.winfo_y()
            ghost.place(x=state["base_sash_x"] + 1, y=ghost_y, width=3, height=ghost_h)
            ghost.lift()
            state["ghost"] = ghost

        def on_motion(e) -> None:
            if not state["dragging"]:
                return
            dpi_scale = state.get("scale", 1.0)
            dx_logical = int(round((e.x_root - state["x_press"]) / dpi_scale))
            # Dragging left (dx < 0) widens the right panel; clamp within [min_w, max_w]
            raw_w = state["start_w"] - dx_logical
            clamped_w = max(state["min_w"], min(state["max_w"], raw_w))
            state["target_w"] = clamped_w
            clamped_dx_phys = int(round((state["start_w"] - clamped_w) * dpi_scale))
            ghost = state.get("ghost")
            if ghost is not None:
                ghost.place(
                    x=state["base_sash_x"] + clamped_dx_phys + 1,
                    y=sash.winfo_y(),
                    width=3,
                    height=max(40, sash.winfo_height()),
                )
                ghost.lift()

        def on_up(_e) -> None:
            if not state["dragging"]:
                return
            state["dragging"] = False
            ghost = state.pop("ghost", None)
            if ghost is not None:
                try:
                    ghost.destroy()
                except Exception:
                    pass
            set_highlight(False)
            on_commit(int(state["target_w"]))

        for w in (sash, hairline):
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)
            w.bind("<ButtonPress-1>", on_press)
            w.bind("<B1-Motion>", on_motion)
            w.bind("<ButtonRelease-1>", on_up)
        return sash

    def _make_v_drag_sash(
        self,
        parent: ctk.CTkBaseClass,
        *,
        get_height,
        get_bounds,
        on_commit,
        invert: bool = False,
    ) -> tk.Frame:
        """Altium-style draggable horizontal splitter (vertical resize) matching _make_drag_sash.

        Uses the exact same 1px hairline -> Altium Blue hover -> 3px #1C97EA ghost guide bar
        so every vertical and horizontal slider across the app looks and feels 100% consistent.
        """
        sash = tk.Frame(parent, bg=BG_WINDOW, height=6, cursor="sb_v_double_arrow")
        hairline = tk.Frame(sash, bg=BORDER_PANEL, height=1, cursor="sb_v_double_arrow")
        hairline.place(relx=0.01, rely=0.5, relwidth=0.98, anchor="w")

        state: dict = {
            "dragging": False,
            "y_press": 0,
            "start_h": 0,
            "scale": 1.0,
            "min_h": 140,
            "max_h": 420,
            "target_h": 220,
            "base_sash_y": 0,
            "ghost": None,
        }

        def set_highlight(active: bool, dragging: bool = False) -> None:
            if dragging:
                sash.configure(bg="#2B4B66")
                hairline.configure(bg=ALTIUM_BLUE_HOVER, height=2)
            elif active:
                sash.configure(bg="#263B4D")
                hairline.configure(bg=ALTIUM_BLUE, height=2)
            else:
                sash.configure(bg=BG_WINDOW)
                hairline.configure(bg=BORDER_PANEL, height=1)

        def on_enter(_e) -> None:
            if not state["dragging"]:
                set_highlight(True)

        def on_leave(_e) -> None:
            if not state["dragging"]:
                set_highlight(False)

        def on_press(e) -> None:
            min_h, max_h = get_bounds()
            start_h = int(get_height())
            dpi_scale = float(self._get_window_scaling() or 1.0)
            state.update(
                dragging=True,
                y_press=e.y_root,
                start_h=start_h,
                scale=dpi_scale,
                min_h=min_h,
                max_h=max(min_h, max_h),
                target_h=max(min_h, min(max_h, start_h)),
                base_sash_y=sash.winfo_y(),
            )
            set_highlight(True, dragging=True)

            ghost = tk.Frame(parent, bg=ALTIUM_BLUE_HOVER, height=3)
            ghost_w = max(80, sash.winfo_width())
            ghost_x = sash.winfo_x()
            ghost.place(x=ghost_x, y=state["base_sash_y"] + 1, width=ghost_w, height=3)
            ghost.lift()
            state["ghost"] = ghost

        def on_motion(e) -> None:
            if not state["dragging"]:
                return
            dpi_scale = state.get("scale", 1.0)
            dy_logical = int(round((e.y_root - state["y_press"]) / dpi_scale))
            raw_h = (state["start_h"] - dy_logical) if invert else (state["start_h"] + dy_logical)
            clamped_h = max(state["min_h"], min(state["max_h"], raw_h))
            state["target_h"] = clamped_h
            actual_dy_logical = (state["start_h"] - clamped_h) if invert else (clamped_h - state["start_h"])
            clamped_dy_phys = int(round(actual_dy_logical * dpi_scale))
            ghost = state.get("ghost")
            if ghost is not None:
                ghost.place(
                    x=sash.winfo_x(),
                    y=state["base_sash_y"] + clamped_dy_phys + 1,
                    width=max(80, sash.winfo_width()),
                    height=3,
                )
                ghost.lift()

        def on_up(_e) -> None:
            if not state["dragging"]:
                return
            state["dragging"] = False
            ghost = state.pop("ghost", None)
            if ghost is not None:
                try:
                    ghost.destroy()
                except Exception:
                    pass
            set_highlight(False)
            on_commit(int(state["target_h"]))

        for w in (sash, hairline):
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)
            w.bind("<ButtonPress-1>", on_press)
            w.bind("<B1-Motion>", on_motion)
            w.bind("<ButtonRelease-1>", on_up)
        return sash

    # ------------------------------------------------------------------
    # Altium Panel Section Helper
    # ------------------------------------------------------------------
    def _make_section(
        self, parent: ctk.CTkBaseClass, title: str
    ) -> tuple[ctk.CTkFrame, ctk.CTkFrame]:
        outer = ctk.CTkFrame(
            parent,
            fg_color=BG_PANEL,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_PANEL,
        )
        outer.grid_columnconfigure(0, weight=1)

        bar = ctk.CTkFrame(outer, fg_color=BG_HEADER, corner_radius=0, height=24)
        bar.grid(row=0, column=0, sticky="ew", padx=1, pady=(1, 0))
        bar.grid_propagate(False)

        ctk.CTkLabel(
            bar,
            text=title.upper(),
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).pack(side="left", padx=8, pady=2)

        body = ctk.CTkFrame(outer, fg_color="transparent", corner_radius=0)
        body.grid(row=1, column=0, sticky="nsew", padx=1, pady=(0, 1))
        body.grid_columnconfigure(0, weight=1)
        return outer, body

    # ------------------------------------------------------------------
    # Root Layout (Top Bar with Tabs + View Container + Status Strip)
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # 0. Slim Altium Designer Menu Bar (Search  Integrate  ...  Auto-Clipboard)
        topbar = ctk.CTkFrame(self, fg_color=BG_MENUBAR, corner_radius=0, height=28)
        topbar.grid(row=0, column=0, sticky="ew")
        topbar.grid_propagate(False)
        topbar.grid_columnconfigure(1, weight=1)

        tabs_box = ctk.CTkFrame(topbar, fg_color="transparent", corner_radius=0)
        tabs_box.grid(row=0, column=0, padx=(4, 0), sticky="ns")

        self._tab_btns: dict[str, ctk.CTkButton] = {}
        for col_i, (tab_key, tab_label, tab_w) in enumerate(
            [("search", "Search", 62), ("integrate", "Integrate", 72), ("attach3d", "Attach 3D", 76)]
        ):
            btn = ctk.CTkButton(
                tabs_box,
                text=tab_label,
                width=tab_w,
                height=24,
                corner_radius=2,
                fg_color="transparent",
                hover_color=BG_MENUBAR_HOVER,
                text_color="#D0D0D0",
                font=ctk.CTkFont(family=FONT_UI, size=11),
                command=lambda k=tab_key: self._switch_tab(k),
            )
            btn.grid(row=0, column=col_i, padx=1, pady=2)
            self._tab_btns[tab_key] = btn

        # Compact Auto-Clipboard toggle on the right of menu bar
        self.auto_clip_var = ctk.BooleanVar(value=bool(self.cfg.get("auto_clipboard", True)))
        ctk.CTkSwitch(
            topbar,
            text="Auto-Clipboard",
            variable=self.auto_clip_var,
            command=self._on_toggle_clipboard,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_SECONDARY,
            progress_color=ALTIUM_BLUE,
            button_color="#DCDCDC",
            button_hover_color="#FFFFFF",
            fg_color="#5A5A5A",
            switch_width=30,
            switch_height=14,
        ).grid(row=0, column=2, padx=10, sticky="e")

        # 1px crisp divider in its own row (never overlaps menu buttons)
        ctk.CTkFrame(self, fg_color=BORDER_PANEL, height=1, corner_radius=0).grid(
            row=1, column=0, sticky="ew"
        )

        # 2. Main Page Container
        self.page_container = ctk.CTkFrame(self, fg_color=BG_WINDOW, corner_radius=0)
        self.page_container.grid(row=2, column=0, sticky="nsew")
        self.page_container.grid_columnconfigure(0, weight=1)
        self.page_container.grid_rowconfigure(0, weight=1)

        self.search_page = ctk.CTkFrame(self.page_container, fg_color=BG_WINDOW, corner_radius=0)
        self.integrate_page = ctk.CTkFrame(self.page_container, fg_color=BG_WINDOW, corner_radius=0)
        self.attach3d_page = ctk.CTkFrame(self.page_container, fg_color=BG_WINDOW, corner_radius=0)

        self._build_search_page(self.search_page)
        self._build_integrate_page(self.integrate_page)
        self._build_attach3d_page(self.attach3d_page)

        # 3. Bottom Altium Status Strip
        status_bar = ctk.CTkFrame(self, fg_color=BG_STATUSBAR, corner_radius=0, height=24)
        status_bar.grid(row=3, column=0, sticky="ew")
        status_bar.grid_propagate(False)
        status_bar.grid_columnconfigure(0, weight=1)

        ctk.CTkFrame(status_bar, fg_color=BORDER_PANEL, height=1, corner_radius=0).place(
            relx=0, rely=0, relwidth=1
        )

        self.status_label = ctk.CTkLabel(
            status_bar,
            text="Ready",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.status_label.grid(row=0, column=0, padx=10, pady=(2, 0), sticky="w")

        ctk.CTkLabel(
            status_bar,
            text="Altium Designer 26  •  IntLib / LibPkg",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_MUTED,
            anchor="e",
        ).grid(row=0, column=1, padx=10, pady=(2, 0), sticky="e")

    def _switch_tab(self, tab_key: str) -> None:
        self._active_tab = tab_key
        for k, btn in self._tab_btns.items():
            if k == tab_key:
                btn.configure(fg_color=BG_MENUBAR_ACTIVE, text_color="#FFFFFF")
            else:
                btn.configure(fg_color="transparent", text_color="#D0D0D0")

        self.search_page.grid_forget()
        self.integrate_page.grid_forget()
        self.attach3d_page.grid_forget()
        if tab_key == "search":
            self.search_page.grid(row=0, column=0, sticky="nsew")
        elif tab_key == "integrate":
            self.integrate_page.grid(row=0, column=0, sticky="nsew")
        else:
            self.attach3d_page.grid(row=0, column=0, sticky="nsew")
            self.after_idle(lambda: self._a3d_render(hq=True))

    # ==================================================================
    # TAB 1: SEARCH & SINGLE .IntLib DOWNLOAD + 3D/2D SPLIT PREVIEW
    # ==================================================================
    def _build_search_page(self, page_host: ctk.CTkFrame) -> None:
        page_host.grid_columnconfigure(0, weight=1)
        page_host.grid_columnconfigure(1, weight=0)
        page_host.grid_rowconfigure(0, weight=1)

        self.search_canvas = tk.Canvas(
            page_host,
            bg=BG_WINDOW,
            bd=0,
            highlightthickness=0,
            yscrollincrement=12,
        )
        self.search_canvas.grid(row=0, column=0, sticky="nsew")

        self.search_vscroll = ttk.Scrollbar(
            page_host,
            orient="vertical",
            command=self.search_canvas.yview,
            style="Altium.Vertical.TScrollbar",
        )
        self.search_vscroll.grid(row=0, column=1, sticky="ns")
        self.search_canvas.configure(yscrollcommand=self.search_vscroll.set)

        self.search_content = ctk.CTkFrame(
            self.search_canvas,
            fg_color=BG_WINDOW,
            corner_radius=0,
        )
        self._search_canvas_win = self.search_canvas.create_window(
            (0, 0),
            window=self.search_content,
            anchor="nw",
        )

        def _do_sync_search_scroll() -> None:
            self._scroll_sync_after_id = None
            cw = self.search_canvas.winfo_width()
            ch = self.search_canvas.winfo_height()
            if cw <= 1 or ch <= 1:
                return
            req_h = self.search_content.winfo_reqheight()
            metrics = (cw, ch, req_h)
            if metrics == self._last_scroll_metrics:
                return
            self._last_scroll_metrics = metrics
            target_h = max(ch, req_h)
            self.search_canvas.itemconfigure(self._search_canvas_win, width=cw, height=target_h)
            self.search_canvas.configure(scrollregion=(0, 0, cw, target_h))
            if req_h <= ch:
                self.search_canvas.yview_moveto(0.0)

        def _sync_search_scroll(_event=None) -> None:
            if self._scroll_sync_after_id is None:
                self._scroll_sync_after_id = self.after_idle(_do_sync_search_scroll)

        self._sync_search_scroll = _do_sync_search_scroll
        self.search_canvas.bind("<Configure>", _sync_search_scroll)
        self.search_content.bind("<Configure>", _sync_search_scroll)

        def _on_search_wheel(event) -> None:
            if self._active_tab != "search":
                return
            # Fast early exit if page doesn't need vertical scrolling
            if self.search_content.winfo_reqheight() <= self.search_canvas.winfo_height() + 2:
                return
            # Let inner scrollable/zoomable widgets handle their own mousewheel
            cur = event.widget
            inner_targets = (
                getattr(self, "hits_tree", None),
                getattr(self, "history_scroll", None),
                getattr(self, "preview_pane", None),
                getattr(self, "sym_3d_canvas", None),
            )
            while cur is not None:
                if cur in inner_targets:
                    return
                cur = getattr(cur, "master", None)
            delta = -1 if event.delta > 0 else 1
            self.search_canvas.yview_scroll(delta * 3, "units")

        self.bind_all("<MouseWheel>", _on_search_wheel, add="+")

        parent = self.search_content
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=0)  # Search (pinned)
        parent.grid_rowconfigure(1, weight=0)  # Component Properties (resizable via Altium slider)
        parent.grid_rowconfigure(2, weight=0)  # Vertical Altium Blue slider 1
        parent.grid_rowconfigure(3, weight=0)  # Export (natural height — never clipped!)
        parent.grid_rowconfigure(4, weight=0)  # Vertical Altium Blue slider 2
        parent.grid_rowconfigure(5, weight=1)  # Recent Exports & 3D Preview (fills remaining height)

        # 1. Search Bar Section (pinned cleanly at top — never clipped by vertical splitter)
        search_outer, search_body = self._make_section(parent, "Search")
        search_outer.grid(row=0, column=0, padx=8, pady=(8, 4), sticky="ew")
        search_body.grid_columnconfigure(0, weight=1)

        search_row = ctk.CTkFrame(search_body, fg_color="transparent")
        search_row.grid(row=0, column=0, padx=8, pady=7, sticky="ew")
        search_row.grid_columnconfigure(2, weight=1)

        self.search_source_var = ctk.StringVar(value="LCSC")
        self.search_source_btn = ctk.CTkFrame(
            search_row,
            width=142,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            cursor="hand2",
        )
        self.search_source_btn.grid(row=0, column=0, padx=(0, 6))
        self.search_source_btn.grid_propagate(False)
        self.search_source_btn.grid_columnconfigure(0, weight=1)
        self.search_source_btn.grid_rowconfigure(0, weight=1)

        self.search_source_lbl = ctk.CTkLabel(
            self.search_source_btn,
            text="LCSC",
            anchor="w",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11, weight="bold"),
            cursor="hand2",
        )
        self.search_source_lbl.grid(row=0, column=0, padx=(8, 4), sticky="w")

        self.search_source_arrow = ctk.CTkLabel(
            self.search_source_btn,
            text="▾",
            anchor="e",
            text_color=TEXT_SECONDARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            cursor="hand2",
        )
        self.search_source_arrow.grid(row=0, column=1, padx=(0, 8), sticky="e")

        def _src_btn_hover(active: bool) -> None:
            # Stay neutral Altium gray when hovering the closed button (blue only inside open menu)
            self.search_source_btn.configure(fg_color=BG_BTN_HOVER if active else BG_BTN)

        for _w in (self.search_source_btn, self.search_source_lbl, self.search_source_arrow):
            _w.bind("<Enter>", lambda _e: _src_btn_hover(True))
            _w.bind("<Leave>", lambda _e: _src_btn_hover(False))
            _w.bind("<Button-1>", lambda _e: self._toggle_search_source_popup())

        self.uc_fp_only_var = ctk.BooleanVar(value=False)
        self.uc_fp_only_chk = ctk.CTkCheckBox(
            search_row,
            text="FP Only",
            variable=self.uc_fp_only_var,
            width=72,
            checkbox_width=15,
            checkbox_height=15,
            corner_radius=2,
            border_width=1,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_SECONDARY,
        )
        # Shown only when 'User Contributed' source is selected

        self.search_var = ctk.StringVar()
        self.search_entry = ctk.CTkEntry(
            search_row,
            textvariable=self.search_var,
            placeholder_text="LCSC Part # (e.g. C465406), URL, or MPN...",
            height=28,
            corner_radius=2,
            border_width=1,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            placeholder_text_color=TEXT_MUTED,
            font=ctk.CTkFont(family=FONT_UI, size=12),
        )
        self.search_entry.grid(row=0, column=2, padx=(0, 6), sticky="ew")
        self.search_entry.bind("<Return>", lambda _e: self._start_search())

        self.paste_btn = ctk.CTkButton(
            search_row,
            text="Paste",
            width=64,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._paste_and_search,
        )
        self.paste_btn.grid(row=0, column=3, padx=(0, 6))

        self.search_btn = ctk.CTkButton(
            search_row,
            text="Search",
            width=78,
            height=28,
            corner_radius=2,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=11, weight="bold"),
            command=self._on_search_or_cancel,
        )
        self.search_btn.grid(row=0, column=4, padx=(0, 6))

        self.refresh_btn = ctk.CTkButton(
            search_row,
            text="↻",
            width=30,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=14, weight="bold"),
            command=self._refresh_current_fetch,
        )
        self.refresh_btn.grid(row=0, column=5)

        self._search_hits_data: list[SearchHit] = []
        self._search_hits_by_iid: dict[str, SearchHit] = {}
        self._search_last_keyword: str = ""
        self._search_last_source: str = "lcsc"
        self._search_cur_page: int = 1
        self._search_total_pages: int = 1
        self._search_total_count: int = 0
        self._suppress_tree_select: bool = False

        self.hits_container = ctk.CTkFrame(
            search_body,
            fg_color=BG_INPUT,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_PANEL,
        )
        self.hits_container.grid_columnconfigure(0, weight=1)

        hits_hdr = ctk.CTkFrame(self.hits_container, fg_color=BG_HEADER, corner_radius=0, height=24)
        hits_hdr.grid(row=0, column=0, sticky="ew")
        hits_hdr.grid_propagate(False)
        hits_hdr.grid_columnconfigure(0, weight=1)

        self.hits_hdr_lbl = ctk.CTkLabel(
            hits_hdr,
            text="Search Results — click or use ↑/↓ to preview",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self.hits_hdr_lbl.grid(row=0, column=0, padx=8, sticky="w")

        self.btn_hits_more = ctk.CTkButton(
            hits_hdr,
            text="+ Load More",
            width=82,
            height=18,
            corner_radius=1,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=9, weight="bold"),
            command=self._load_more_search_results,
        )
        # Packed/gridded dynamically when more pages exist

        ctk.CTkButton(
            hits_hdr,
            text="✕ Hide",
            width=50,
            height=18,
            corner_radius=1,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=9),
            command=self._hide_hits,
        ).grid(row=0, column=2, padx=(4, 4), pady=3)

        self.hits_tree_wrap = ctk.CTkFrame(
            self.hits_container,
            fg_color=BG_INPUT,
            corner_radius=0,
            border_width=0,
            height=self._hits_table_height,
        )
        self.hits_tree_wrap.grid(row=1, column=0, sticky="nsew")
        self.hits_tree_wrap.grid_propagate(False)
        self.hits_tree_wrap.grid_columnconfigure(0, weight=1)
        self.hits_tree_wrap.grid_rowconfigure(0, weight=1)

        self.hits_tree = ttk.Treeview(
            self.hits_tree_wrap,
            columns=("c1", "c2", "c3", "c4"),
            show="headings",
            height=6,
            selectmode="browse",
            style="Altium.Treeview",
        )
        self.hits_tree.grid(row=0, column=0, sticky="nsew")
        self.hits_tree.tag_configure("even", background=BG_INPUT, foreground=TEXT_PRIMARY)
        self.hits_tree.tag_configure("odd", background=BG_ROW_ALT, foreground=TEXT_PRIMARY)
        self.hits_tree.tag_configure("hover", background="#146DA8", foreground="#FFFFFF")
        self.hits_tree.bind("<<TreeviewSelect>>", self._on_hits_tree_select)
        self.hits_tree.bind("<Motion>", self._on_hits_tree_motion)
        self.hits_tree.bind("<Leave>", self._on_hits_tree_leave)

        hits_vscroll = ttk.Scrollbar(
            self.hits_tree_wrap,
            orient="vertical",
            command=self.hits_tree.yview,
            style="Altium.Vertical.TScrollbar",
        )
        hits_vscroll.grid(row=0, column=1, sticky="ns")
        self.hits_tree.configure(yscrollcommand=hits_vscroll.set)

        # Unified Altium Blue vertical slider at bottom of Search Results table
        def _hits_table_bounds() -> tuple[int, int]:
            dpi_scale = float(self._get_window_scaling() or 1.0)
            total_h = parent.winfo_height() / dpi_scale
            max_h = max(140, min(340, int(total_h * 0.42))) if total_h > 400 else 300
            return (96, max_h)

        def _commit_hits_table_h(new_h: int) -> None:
            min_h, max_h = _hits_table_bounds()
            new_h = max(min_h, min(max_h, new_h))
            self._hits_table_height = new_h
            self.hits_tree_wrap.configure(height=new_h)
            self.cfg["hits_table_height"] = new_h
            _save_config(self.cfg)

        self.hits_v_sash = self._make_v_drag_sash(
            self.hits_container,
            get_height=lambda: self._hits_table_height,
            get_bounds=_hits_table_bounds,
            on_commit=_commit_hits_table_h,
        )
        self.hits_v_sash.grid(row=2, column=0, sticky="ew")

        # 2. Component Properties Section (resizable height via unified Altium Blue slider)
        comp_outer, comp_body = self._make_section(parent, "Component Properties")
        self.comp_outer = comp_outer
        comp_outer.configure(height=self._comp_panel_height)
        comp_outer.grid(row=1, column=0, padx=8, pady=(2, 0), sticky="ew")
        comp_outer.grid_propagate(False)
        comp_outer.grid_rowconfigure(1, weight=1)
        comp_body.grid_rowconfigure(0, weight=1)
        comp_body.grid_columnconfigure(1, weight=1)
        comp_body.grid_columnconfigure(2, weight=0)
        comp_body.grid_columnconfigure(3, weight=0)

        self.thumb_box = ctk.CTkFrame(
            comp_body,
            width=144,
            height=144,
            corner_radius=2,
            fg_color="#FFFFFF",
            border_width=1,
            border_color=BORDER_INPUT,
        )
        self.thumb_box.grid(row=0, column=0, padx=(10, 12), pady=10, sticky="nw")
        self.thumb_box.grid_propagate(False)

        self.thumb_label = ctk.CTkLabel(
            self.thumb_box,
            text="No Preview",
            text_color="#7A7A80",
            font=ctk.CTkFont(family=FONT_UI, size=10),
        )
        self.thumb_label.place(relx=0.5, rely=0.5, anchor="center")

        props = ctk.CTkFrame(comp_body, fg_color="transparent")
        props.grid(row=0, column=1, padx=(0, 10), pady=8, sticky="nsew")
        props.grid_columnconfigure(1, weight=1)

        title_row = ctk.CTkFrame(props, fg_color="transparent")
        title_row.grid(row=0, column=0, columnspan=2, pady=(0, 5), sticky="ew")
        title_row.grid_columnconfigure(0, weight=1)

        self.lbl_title = ctk.CTkLabel(
            title_row,
            text="No component selected",
            font=ctk.CTkFont(family=FONT_UI, size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_title.grid(row=0, column=0, sticky="w")

        links_row = ctk.CTkFrame(title_row, fg_color="transparent")
        links_row.grid(row=0, column=1, sticky="e")

        self.lbl_lcsc_code = ctk.CTkLabel(
            links_row,
            text="",
            font=ctk.CTkFont(family=FONT_MONO, size=11, weight="bold"),
            text_color=ALTIUM_GOLD,
            padx=6,
        )
        self.lbl_lcsc_code.pack(side="left", padx=(0, 6))

        self.btn_datasheet = ctk.CTkButton(
            links_row,
            text="Datasheet",
            width=72,
            height=23,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            state="disabled",
            command=self._open_datasheet,
        )
        self.btn_datasheet.pack(side="left", padx=(0, 4))

        self.btn_lcsc = ctk.CTkButton(
            links_row,
            text="LCSC",
            width=52,
            height=23,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            state="disabled",
            command=self._open_lcsc,
        )
        self.btn_lcsc.pack(side="left")

        self._prop_labels: dict[str, ctk.CTkLabel] = {}
        for row_i, (key, caption) in enumerate(
            [
                ("mfr", "Manufacturer"),
                ("mpn", "MPN / Package"),
                ("supply", "Price / Stock"),
                ("desc", "Description"),
                ("model3d", "3D STEP Model"),
            ],
            start=1,
        ):
            ctk.CTkLabel(
                props,
                text=caption,
                width=96,
                anchor="w",
                font=ctk.CTkFont(family=FONT_UI, size=11),
                text_color=TEXT_SECONDARY,
            ).grid(row=row_i, column=0, padx=(0, 8), pady=1, sticky="nw")

            val_lbl = ctk.CTkLabel(
                props,
                text="—",
                anchor="w",
                justify="left",
                wraplength=360,
                font=ctk.CTkFont(family=FONT_UI, size=11),
                text_color=TEXT_PRIMARY,
            )
            val_lbl.grid(row=row_i, column=1, pady=1, sticky="ew")
            self._prop_labels[key] = val_lbl

        # Dynamically adapt description wraplength when slider/window resizes so buttons never clip
        self._props_wrap_after_id: str | None = None

        def _on_props_configure(e) -> None:
            if e.width < 120:
                return
            if self._props_wrap_after_id is not None:
                try:
                    self.after_cancel(self._props_wrap_after_id)
                except Exception:
                    pass
            dpi_scale = float(self._get_window_scaling() or 1.0)
            logical_w = e.width / dpi_scale
            target_wrap = max(130, int(round(logical_w - 118)))
            self._props_wrap_after_id = self.after(
                30,
                lambda tw=target_wrap: [
                    lbl.configure(wraplength=tw) for lbl in self._prop_labels.values()
                ],
            )

        props.bind("<Configure>", _on_props_configure)

        # Draggable Altium-style horizontal slider between Component Properties and Symbol Preview Card
        def _sym_card_bounds() -> tuple[int, int]:
            dpi_scale = float(self._get_window_scaling() or 1.0)
            total_logical = comp_body.winfo_width() / dpi_scale
            max_w = max(224, min(420, int(total_logical - 480))) if total_logical > 200 else 360
            return (224, max_w)

        def _commit_sym_card_w(new_w: int) -> None:
            min_w, max_w = _sym_card_bounds()
            new_w = max(min_w, min(max_w, new_w))
            self._sym_card_width = new_w
            self.sym_card.configure(width=new_w)
            self.sym_preview_box.configure(width=max(190, new_w - 10))
            self.cfg["sym_card_width"] = new_w
            _save_config(self.cfg)
            self.update_idletasks()
            self._render_symbol_preview_card()

        self.sym_sash = self._make_drag_sash(
            comp_body,
            get_width=lambda: self._sym_card_width,
            get_bounds=_sym_card_bounds,
            on_commit=_commit_sym_card_w,
        )
        self.sym_sash.grid(row=0, column=2, padx=(0, 4), pady=8, sticky="ns")

        # Clamp initial loaded width safely
        self._sym_card_width = max(224, min(420, self._sym_card_width))

        # Right-hand Schematic Symbol Preview & Source Selector Card (EasyEDA vs Celestial)
        self.sym_card = ctk.CTkFrame(
            comp_body,
            width=self._sym_card_width,
            fg_color=BG_ROW_ALT,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_PANEL,
        )
        self.sym_card.grid(row=0, column=3, padx=(0, 10), pady=8, sticky="ns")
        self.sym_card.grid_propagate(False)
        self.sym_card.grid_columnconfigure(0, weight=1)
        self.sym_card.grid_rowconfigure(1, weight=1)
        sym_card = self.sym_card

        sym_hdr = ctk.CTkFrame(sym_card, fg_color="transparent")
        self.sym_hdr = sym_hdr
        sym_hdr.grid(row=0, column=0, padx=5, pady=(5, 4), sticky="ew")
        sym_hdr.grid_columnconfigure(0, weight=1)
        sym_hdr.grid_columnconfigure(1, weight=1)

        # Alternate header shown in User Contributed mode (Footprint-only preview, no Celestial compare)
        self.uc_fp_hdr = ctk.CTkFrame(sym_card, fg_color=BG_HEADER, corner_radius=2, height=22)
        self.uc_fp_hdr.grid_propagate(False)
        self.uc_fp_hdr.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.uc_fp_hdr,
            text="PCB Footprint Preview",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).grid(row=0, column=0, padx=7, sticky="w")

        self.btn_sym_easyeda = ctk.CTkButton(
            sym_hdr,
            text="EasyEDA",
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=lambda: self._set_symbol_source("easyeda"),
        )
        self.btn_sym_easyeda.grid(row=0, column=0, padx=(0, 3), sticky="ew")

        self.btn_sym_celestial = ctk.CTkButton(
            sym_hdr,
            text="Celestial",
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_SECONDARY,
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=lambda: self._set_symbol_source("celestial"),
        )
        self.btn_sym_celestial.grid(row=0, column=1, padx=(0, 3), sticky="ew")

        self.btn_sym_compare = ctk.CTkButton(
            sym_hdr,
            text="⤢",
            width=24,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._open_symbol_compare_dialog,
        )
        self.btn_sym_compare.grid(row=0, column=2)

        self.sym_preview_box = ctk.CTkFrame(
            sym_card,
            width=max(210, self._sym_card_width - 10),
            height=116,
            corner_radius=2,
            fg_color="#FAF9F0",
            border_width=1,
            border_color=BORDER_INPUT,
        )
        self.sym_preview_box.grid(row=1, column=0, padx=5, pady=(0, 4), sticky="nsew")
        self.sym_preview_box.grid_propagate(False)

        self.sym_preview_label = ctk.CTkLabel(
            self.sym_preview_box,
            text="Symbol Preview",
            text_color="#808078",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            cursor="hand2",
        )
        self.sym_preview_label.place(relx=0.5, rely=0.5, anchor="center")
        self.sym_preview_label.bind("<Button-1>", self._on_preview_card_click)

        # In-place 3D STEP canvas inside sym_preview_box (shown only when 3D toggle is active)
        self.sym_3d_canvas = tk.Canvas(
            self.sym_preview_box,
            bg="#F7F7F7",
            bd=0,
            highlightthickness=0,
            cursor="fleur",
        )
        self.sym_3d_canvas.bind("<ButtonPress-1>", self._on_sym3d_press)
        self.sym_3d_canvas.bind("<B1-Motion>", self._on_sym3d_drag)
        self.sym_3d_canvas.bind("<ButtonRelease-1>", self._on_sym3d_release)
        self.sym_3d_canvas.bind("<Double-Button-1>", self._on_sym3d_reset)
        self.sym_3d_canvas.bind("<MouseWheel>", self._on_sym3d_wheel)

        # Compact 3D STEP toggle button pinned at bottom-left corner of preview box
        self.btn_preview_3d = ctk.CTkButton(
            self.sym_preview_box,
            text="3D",
            width=34,
            height=20,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN_DISABLED,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            state="disabled",
            command=self._toggle_sym_box_3d,
        )
        self.btn_preview_3d.place(relx=0.0, rely=1.0, x=5, y=-5, anchor="sw")
        self.btn_preview_3d.lift()

        # Row 2A (EasyEDA mode only): Dedicated W & H symbol spacing controls
        self.easyeda_spacing_row = ctk.CTkFrame(sym_card, fg_color="transparent")
        self.easyeda_spacing_row.grid(row=2, column=0, padx=5, pady=(0, 5), sticky="ew")
        self.easyeda_spacing_row.grid_columnconfigure(0, weight=1)
        self.easyeda_spacing_row.grid_columnconfigure(1, weight=1)

        w_grp = ctk.CTkFrame(self.easyeda_spacing_row, fg_color="transparent")
        w_grp.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        w_grp.grid_columnconfigure(2, weight=1)
        ctk.CTkLabel(
            w_grp, text="W", width=12, anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"), text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 2))
        ctk.CTkButton(
            w_grp, text="-", width=20, height=22, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=11, weight="bold"),
            command=lambda: self._nudge_sym_dim("w", -200.0),
        ).grid(row=0, column=1)
        self.btn_sym_w_val = ctk.CTkButton(
            w_grp, text="Auto", width=34, height=22, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_INPUT, hover_color=BG_BTN_HOVER,
            text_color=TEXT_SECONDARY, font=ctk.CTkFont(family=FONT_UI, size=9, weight="bold"),
            command=lambda: self._reset_sym_dim("w"),
        )
        self.btn_sym_w_val.grid(row=0, column=2, padx=2, sticky="ew")
        ctk.CTkButton(
            w_grp, text="+", width=20, height=22, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=11, weight="bold"),
            command=lambda: self._nudge_sym_dim("w", 200.0),
        ).grid(row=0, column=3)

        h_grp = ctk.CTkFrame(self.easyeda_spacing_row, fg_color="transparent")
        h_grp.grid(row=0, column=1, padx=(4, 0), sticky="ew")
        h_grp.grid_columnconfigure(2, weight=1)
        ctk.CTkLabel(
            h_grp, text="H", width=12, anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"), text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 2))
        ctk.CTkButton(
            h_grp, text="-", width=20, height=22, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=11, weight="bold"),
            command=lambda: self._nudge_sym_dim("h", -200.0),
        ).grid(row=0, column=1)
        self.btn_sym_h_val = ctk.CTkButton(
            h_grp, text="Auto", width=34, height=22, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_INPUT, hover_color=BG_BTN_HOVER,
            text_color=TEXT_SECONDARY, font=ctk.CTkFont(family=FONT_UI, size=9, weight="bold"),
            command=lambda: self._reset_sym_dim("h"),
        )
        self.btn_sym_h_val.grid(row=0, column=2, padx=2, sticky="ew")
        ctk.CTkButton(
            h_grp, text="+", width=20, height=22, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=11, weight="bold"),
            command=lambda: self._nudge_sym_dim("h", 200.0),
        ).grid(row=0, column=3)

        # Row 2B (Celestial mode only): Celestial template selector (Resistor, Diode, All...)
        tpl_row = ctk.CTkFrame(sym_card, fg_color="transparent")
        self.sym_tpl_row = tpl_row
        tpl_row.grid_columnconfigure(0, weight=1)

        self.celestial_tpl_var = ctk.StringVar(value=CELESTIAL_TEMPLATES[0].label)
        self.celestial_menu = ctk.CTkOptionMenu(
            tpl_row,
            variable=self.celestial_tpl_var,
            values=[t.label for t in CELESTIAL_TEMPLATES],
            height=22,
            corner_radius=2,
            fg_color=BG_INPUT,
            button_color=BG_BTN,
            button_hover_color=BG_BTN_HOVER,
            dropdown_fg_color=BG_PANEL,
            dropdown_hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            command=self._on_celestial_template_selected,
        )
        self.celestial_menu.grid(row=0, column=0, padx=(0, 3), sticky="ew")

        self.btn_browse_all = ctk.CTkButton(
            tpl_row,
            text="All…",
            width=36,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=self._open_symbol_compare_dialog,
        )
        self.btn_browse_all.grid(row=0, column=1)

        self.lbl_pin_safety = ctk.CTkLabel(
            sym_card,
            text="EasyEDA symbol",
            anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=9),
            text_color=TEXT_MUTED,
        )

        # Unified Altium Blue vertical slider between Component Properties & Export
        def _comp_panel_bounds() -> tuple[int, int]:
            dpi_scale = float(self._get_window_scaling() or 1.0)
            total_h = parent.winfo_height() / dpi_scale
            exp_h = self.exp_outer.winfo_height() / dpi_scale if self.exp_outer.winfo_height() > 10 else 176
            search_h = search_outer.winfo_height() / dpi_scale if search_outer.winfo_height() > 10 else 68
            max_h = max(236, min(380, int(total_h - search_h - exp_h - 110))) if total_h > 400 else 360
            return (232, max_h)

        def _commit_comp_panel_h(new_h: int) -> None:
            min_h, max_h = _comp_panel_bounds()
            new_h = max(min_h, min(max_h, new_h))
            self._comp_panel_height = new_h
            self.comp_outer.configure(height=new_h)
            self.cfg["comp_panel_height"] = new_h
            _save_config(self.cfg)
            self._render_symbol_preview_card()

        self.comp_exp_sash = self._make_v_drag_sash(
            parent,
            get_height=lambda: self._comp_panel_height,
            get_bounds=_comp_panel_bounds,
            on_commit=_commit_comp_panel_h,
        )
        self.comp_exp_sash.grid(row=2, column=0, padx=8, pady=1, sticky="ew")

        # 3. Export Section (natural content height — Download .IntLib is NEVER clipped!)
        exp_outer, exp_body = self._make_section(parent, "Export")
        self.exp_outer = exp_outer
        exp_outer.grid(row=3, column=0, padx=8, pady=0, sticky="ew")
        exp_body.grid_columnconfigure(0, weight=1)

        dir_row = ctk.CTkFrame(exp_body, fg_color="transparent")
        dir_row.grid(row=0, column=0, padx=8, pady=(7, 5), sticky="ew")
        dir_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            dir_row,
            text="Output",
            width=62,
            anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 6), sticky="w")

        self.dir_var = ctk.StringVar(value=str(self.output_dir))
        ctk.CTkEntry(
            dir_row,
            textvariable=self.dir_var,
            height=27,
            corner_radius=2,
            border_width=1,
            state="readonly",
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_MONO, size=11),
        ).grid(row=0, column=1, padx=(0, 6), sticky="ew")

        ctk.CTkButton(
            dir_row,
            text="...",
            width=34,
            height=27,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._choose_output_dir,
        ).grid(row=0, column=2, padx=(0, 4))

        ctk.CTkButton(
            dir_row,
            text="Open",
            width=56,
            height=27,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._open_output_dir,
        ).grid(row=0, column=3)

        # Collapsible Datasheet PDF Output Folder row (shown only when 'Save Datasheet (.PDF)' is checked)
        self.ds_dir_row = ctk.CTkFrame(exp_body, fg_color="transparent")
        self.ds_dir_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            self.ds_dir_row,
            text="Datasheet",
            width=62,
            anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 6), sticky="w")

        self.ds_dir_var = ctk.StringVar(value=str(self.datasheet_dir))
        ctk.CTkEntry(
            self.ds_dir_row,
            textvariable=self.ds_dir_var,
            height=27,
            corner_radius=2,
            border_width=1,
            state="readonly",
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_MONO, size=11),
        ).grid(row=0, column=1, padx=(0, 6), sticky="ew")

        ctk.CTkButton(
            self.ds_dir_row,
            text="...",
            width=34,
            height=27,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._choose_datasheet_dir,
        ).grid(row=0, column=2, padx=(0, 4))

        ctk.CTkButton(
            self.ds_dir_row,
            text="Open",
            width=56,
            height=27,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._open_datasheet_dir,
        ).grid(row=0, column=3)

        opt_row = ctk.CTkFrame(exp_body, fg_color="transparent")
        opt_row.grid(row=2, column=0, padx=8, pady=(0, 7), sticky="ew")
        opt_row.grid_columnconfigure(4, weight=1)

        self.altium_style_var = ctk.BooleanVar(
            value=bool(self.cfg.get("altium_native_style", True))
        )
        ctk.CTkCheckBox(
            opt_row,
            text="Altium Native Style",
            variable=self.altium_style_var,
            command=self._on_toggle_altium_style,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=2,
            border_width=1,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, padx=(0, 12), sticky="w")

        self.auto_celestial_var = ctk.BooleanVar(
            value=bool(self.cfg.get("auto_celestial", True))
        )
        ctk.CTkCheckBox(
            opt_row,
            text="Auto Celestial",
            variable=self.auto_celestial_var,
            command=self._on_toggle_auto_celestial,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=2,
            border_width=1,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, padx=(0, 12), sticky="w")

        self.save_sources_var = ctk.BooleanVar(
            value=bool(self.cfg.get("save_sources", False))
        )
        ctk.CTkCheckBox(
            opt_row,
            text="Save Sources (.SchLib / .PcbLib / .STEP)",
            variable=self.save_sources_var,
            command=self._on_toggle_sources,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=2,
            border_width=1,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=2, padx=(0, 12), sticky="w")

        self.save_datasheet_var = ctk.BooleanVar(
            value=bool(self.cfg.get("save_datasheet", False))
        )
        ctk.CTkCheckBox(
            opt_row,
            text="Save Datasheet (.PDF)",
            variable=self.save_datasheet_var,
            command=self._on_toggle_save_datasheet,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=2,
            border_width=1,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            border_color=BORDER_INPUT,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=3, sticky="w")

        rot_box = ctk.CTkFrame(opt_row, fg_color="transparent")
        rot_box.grid(row=0, column=4, sticky="e")

        ctk.CTkLabel(
            rot_box,
            text="3D Rot Z",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).pack(side="left", padx=(0, 6))

        self.rot_z_var = ctk.StringVar(value="0°")
        ctk.CTkOptionMenu(
            rot_box,
            variable=self.rot_z_var,
            values=["0°", "90°", "180°", "270°"],
            width=72,
            height=24,
            corner_radius=2,
            fg_color=BG_INPUT,
            button_color=BG_BTN,
            button_hover_color=BG_BTN_HOVER,
            dropdown_fg_color=BG_PANEL,
            dropdown_hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
        ).pack(side="left")

        self.download_btn = ctk.CTkButton(
            exp_body,
            text="Download .IntLib",
            height=33,
            corner_radius=2,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=12, weight="bold"),
            state="disabled",
            command=self._start_download,
        )
        self.download_btn.grid(row=3, column=0, padx=8, pady=(0, 7), sticky="ew")
        self._sync_datasheet_dir_visibility()

        # Matching Altium Blue vertical slider between Export & Recent Exports
        self.exp_hist_sash = self._make_v_drag_sash(
            parent,
            get_height=lambda: self._comp_panel_height,
            get_bounds=_comp_panel_bounds,
            on_commit=_commit_comp_panel_h,
        )
        self.exp_hist_sash.grid(row=4, column=0, padx=8, pady=1, sticky="ew")

        # 4. Recent Exports + Split 3D/2D Preview Pane (Altium style with draggable slider!)
        hist_outer, hist_body = self._make_section(parent, "Recent Exports")
        hist_outer.grid(row=5, column=0, padx=8, pady=(0, 6), sticky="nsew")
        hist_outer.grid_rowconfigure(1, weight=1)
        hist_body.grid_rowconfigure(0, weight=1)
        hist_body.grid_columnconfigure(0, weight=1)
        hist_body.grid_columnconfigure(1, weight=0)
        hist_body.grid_columnconfigure(2, weight=0)

        self.history_scroll = ctk.CTkScrollableFrame(
            hist_body,
            height=130,
            fg_color=BG_INPUT,
            corner_radius=0,
        )
        self.history_scroll.grid(row=0, column=0, padx=6, pady=6, sticky="nsew")
        self.history_scroll.grid_columnconfigure(0, weight=1)

        self.empty_hist_lbl = ctk.CTkLabel(
            self.history_scroll,
            text="No exports yet. Copy an LCSC part # (e.g. C465406) to begin.",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_MUTED,
        )
        self.empty_hist_lbl.pack(pady=18)

        # Draggable Altium-style horizontal slider + Collapsible 3D/2D Footprint Preview Pane
        def _preview_pane_bounds() -> tuple[int, int]:
            dpi_scale = float(self._get_window_scaling() or 1.0)
            total_logical = hist_body.winfo_width() / dpi_scale
            max_w = max(210, min(560, int(total_logical - 280))) if total_logical > 300 else 540
            return (190, max_w)

        def _commit_preview_pane_w(new_w: int) -> None:
            min_w, max_w = _preview_pane_bounds()
            new_w = max(min_w, min(max_w, new_w))
            self._preview_pane_width = new_w
            self.preview_pane.configure(width=new_w)
            self.cfg["preview_pane_width"] = new_w
            _save_config(self.cfg)
            self.update_idletasks()
            self.preview_pane._render(hq=True)

        self.preview_divider = self._make_drag_sash(
            hist_body,
            get_width=lambda: self._preview_pane_width,
            get_bounds=_preview_pane_bounds,
            on_commit=_commit_preview_pane_w,
        )
        self.preview_pane = AltiumPreviewPane(hist_body, on_hide=self._hide_preview_pane)
        self.preview_pane.configure(width=self._preview_pane_width)

    def _show_preview_pane(self) -> None:
        if not self._preview_visible:
            self._preview_visible = True
            self.preview_divider.grid(row=0, column=1, pady=4, sticky="ns")
            self.preview_pane.grid(row=0, column=2, padx=(0, 6), pady=6, sticky="nsew")

    def _hide_preview_pane(self) -> None:
        if self._preview_visible:
            self._preview_visible = False
            self.preview_divider.grid_forget()
            self.preview_pane.grid_forget()

    def _open_3d_preview_for_intlib(self, intlib_path: Path) -> None:
        self._preview_current_path = intlib_path
        self._show_preview_pane()
        self.preview_pane.show_loading(intlib_path.stem)
        self._set_status(f"Loading 3D preview for {intlib_path.name}...", ALTIUM_BLUE_HOVER)

        def worker() -> None:
            try:
                asset = load_preview_from_intlib(intlib_path)
                self._safe_after(0, lambda: self._on_preview_loaded(asset))
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(0, lambda m=err_msg: self._on_preview_error(m))

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # In-Place 3D STEP Viewer inside Top-Right Preview Box (Component Properties)
    # ------------------------------------------------------------------
    def _exit_sym_box_3d_mode(self) -> None:
        self._sym_box_3d_seq += 1
        self._sym_box_3d_mode = False
        self.sym_3d_canvas.place_forget()
        has_step = bool(self.current_bundle and self.current_bundle.step_bytes)
        self.btn_preview_3d.configure(
            text="3D",
            state="normal" if has_step else "disabled",
            fg_color=ALTIUM_BLUE if has_step else BG_BTN_DISABLED,
            hover_color=ALTIUM_BLUE_HOVER if has_step else BG_BTN_DISABLED,
            text_color="#FFFFFF" if has_step else TEXT_MUTED,
        )
        self.btn_preview_3d.lift()

    def _toggle_sym_box_3d(self) -> None:
        if self._sym_box_3d_mode:
            self._exit_sym_box_3d_mode()
            self._render_symbol_preview_card()
            return

        bundle = self.current_bundle
        if bundle is None or not bundle.step_bytes:
            return

        self._sym_box_3d_mode = True
        self._sym_box_3d_yaw = -38.0
        self._sym_box_3d_pitch = 32.0
        self._sym_box_3d_zoom = 1.0
        back_lbl = "FP" if self._is_user_contributed_preview_mode() else "Sym"
        self.btn_preview_3d.configure(
            text=back_lbl,
            state="normal",
            fg_color=BG_BTN,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
        )
        self.sym_3d_canvas.place(relx=0.0, rely=0.0, relwidth=1.0, relheight=1.0)
        self.btn_preview_3d.lift()

        if self._sym_box_3d_mesh is not None:
            self._render_sym_box_3d(hq=True)
            return

        self.sym_3d_canvas.delete("all")
        self.update_idletasks()
        cw = max(120, self.sym_3d_canvas.winfo_width())
        ch = max(80, self.sym_3d_canvas.winfo_height())
        self.sym_3d_canvas.create_text(
            cw // 2,
            ch // 2,
            text="Loading 3D STEP...",
            fill="#66666C",
            font=(FONT_UI, 9),
        )

        self._sym_box_3d_seq += 1
        seq = self._sym_box_3d_seq
        step_bytes = bundle.step_bytes
        try:
            rot_z = float(self.rot_z_var.get().replace("°", "").strip() or 0.0)
        except Exception:
            rot_z = 0.0

        def worker() -> None:
            try:
                mesh = tessellate_step_to_mesh(step_bytes, rot_z_deg=rot_z)
                self._safe_after(0, lambda s=seq, m=mesh: self._on_sym_box_3d_loaded(s, m))
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(0, lambda s=seq, e=err_msg: self._on_sym_box_3d_error(s, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_sym_box_3d_loaded(self, seq: int, mesh) -> None:
        if seq != self._sym_box_3d_seq or not self._sym_box_3d_mode:
            return
        self._sym_box_3d_mesh = mesh
        self._render_sym_box_3d(hq=True)

    def _on_sym_box_3d_error(self, seq: int, msg: str) -> None:
        if seq != self._sym_box_3d_seq or not self._sym_box_3d_mode:
            return
        self.sym_3d_canvas.delete("all")
        cw = max(120, self.sym_3d_canvas.winfo_width())
        ch = max(80, self.sym_3d_canvas.winfo_height())
        self.sym_3d_canvas.create_text(
            cw // 2,
            ch // 2,
            text=f"3D error:\n{msg[:40]}",
            fill=STATUS_ERR,
            font=(FONT_UI, 9),
        )

    def _render_sym_box_3d(self, *, hq: bool = True) -> None:
        if not self._sym_box_3d_mode or self._sym_box_3d_mesh is None:
            return
        cw = max(120, self.sym_3d_canvas.winfo_width())
        ch = max(80, self.sym_3d_canvas.winfo_height())
        img = render_3d_preview(
            self._sym_box_3d_mesh,
            cw,
            ch,
            yaw_deg=self._sym_box_3d_yaw,
            pitch_deg=self._sym_box_3d_pitch,
            zoom=self._sym_box_3d_zoom,
            supersample=2 if hq else 1,
        )
        photo = ImageTk.PhotoImage(img)
        self.sym_3d_canvas.delete("all")
        self.sym_3d_canvas.create_image(cw // 2, ch // 2, image=photo, anchor="center")
        self._sym_box_3d_photo = photo
        self.btn_preview_3d.lift()

    def _on_sym3d_press(self, event) -> None:
        self._sym_box_3d_drag_last = (event.x, event.y)

    def _on_sym3d_drag(self, event) -> None:
        if not self._sym_box_3d_mode or self._sym_box_3d_mesh is None or self._sym_box_3d_drag_last is None:
            return
        dx = event.x - self._sym_box_3d_drag_last[0]
        dy = event.y - self._sym_box_3d_drag_last[1]
        self._sym_box_3d_drag_last = (event.x, event.y)
        self._sym_box_3d_yaw = (self._sym_box_3d_yaw + dx * 0.8) % 360.0
        self._sym_box_3d_pitch = max(-85.0, min(85.0, self._sym_box_3d_pitch + dy * 0.7))
        if self._sym_box_3d_drag_after is None:
            self._sym_box_3d_drag_after = self.after(16, self._run_sym3d_drag_render)

    def _run_sym3d_drag_render(self) -> None:
        self._sym_box_3d_drag_after = None
        self._render_sym_box_3d(hq=False)

    def _on_sym3d_release(self, _event) -> None:
        self._sym_box_3d_drag_last = None
        if self._sym_box_3d_mode and self._sym_box_3d_mesh is not None:
            if self._sym_box_3d_hq_after:
                try:
                    self.after_cancel(self._sym_box_3d_hq_after)
                except Exception:
                    pass
            self._sym_box_3d_hq_after = self.after(80, lambda: self._render_sym_box_3d(hq=True))

    def _on_sym3d_reset(self, _event) -> None:
        self._sym_box_3d_yaw = -38.0
        self._sym_box_3d_pitch = 32.0
        self._sym_box_3d_zoom = 1.0
        self._render_sym_box_3d(hq=True)

    def _on_sym3d_wheel(self, event) -> None:
        if not self._sym_box_3d_mode or self._sym_box_3d_mesh is None:
            return
        factor = 1.12 if event.delta > 0 else (1.0 / 1.12)
        self._sym_box_3d_zoom = max(0.45, min(3.5, self._sym_box_3d_zoom * factor))
        self._render_sym_box_3d(hq=True)

    def _on_preview_loaded(self, asset: PreviewAsset) -> None:
        self.preview_pane.set_asset(asset)
        self._set_status(f"Previewing {asset.footprint_name}", STATUS_OK)

    def _on_preview_error(self, msg: str) -> None:
        self.preview_pane.show_error(f"Preview failed:\n{msg}")
        self._set_status(f"Preview error: {msg}", STATUS_ERR)

    # ==================================================================
    # TAB 2: INTEGRATE (MULTI-.IntLib -> CUSTOM .LibPkg + .IntLib)
    # ==================================================================
    def _build_integrate_page(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=0)  # Source Libraries (resizable via Altium slider)
        parent.grid_rowconfigure(1, weight=0)  # Vertical Altium Blue slider 1
        parent.grid_rowconfigure(2, weight=0)  # Integrated Library Output (natural height)
        parent.grid_rowconfigure(3, weight=0)  # Vertical Altium Blue slider 2
        parent.grid_rowconfigure(4, weight=1)  # Generated Packages (fills remaining height)

        # 1. Source Libraries Selection Section
        src_outer, src_body = self._make_section(parent, "Source Libraries (.IntLib)")
        self.int_src_outer = src_outer
        src_outer.configure(height=self._int_src_height)
        src_outer.grid(row=0, column=0, padx=8, pady=(8, 0), sticky="ew")
        src_outer.grid_propagate(False)
        src_outer.grid_rowconfigure(1, weight=1)
        src_body.grid_rowconfigure(1, weight=1)
        src_body.grid_columnconfigure(0, weight=1)

        tb = ctk.CTkFrame(src_body, fg_color="transparent")
        tb.grid(row=0, column=0, padx=8, pady=(7, 5), sticky="ew")
        tb.grid_columnconfigure(4, weight=1)

        self.btn_int_add = ctk.CTkButton(
            tb,
            text="+ Add .IntLib Files...",
            width=136,
            height=28,
            corner_radius=2,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=11, weight="bold"),
            command=self._integrate_add_files,
        )
        self.btn_int_add.grid(row=0, column=0, padx=(0, 6))

        self.btn_int_folder = ctk.CTkButton(
            tb,
            text="Add Folder...",
            width=96,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._integrate_add_folder,
        )
        self.btn_int_folder.grid(row=0, column=1, padx=(0, 6))

        self.btn_int_clear = ctk.CTkButton(
            tb,
            text="Clear",
            width=62,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_SECONDARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._integrate_clear,
        )
        self.btn_int_clear.grid(row=0, column=2)

        self.lbl_int_summary = ctk.CTkLabel(
            tb,
            text="0 libraries selected",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
            anchor="e",
        )
        self.lbl_int_summary.grid(row=0, column=4, sticky="e")

        self.int_list_scroll = ctk.CTkScrollableFrame(
            src_body,
            fg_color=BG_INPUT,
            corner_radius=0,
        )
        self.int_list_scroll.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")
        self.int_list_scroll.grid_columnconfigure(0, weight=1)

        # Unified Altium Blue vertical slider between Source Libraries & Output Config
        def _int_src_bounds() -> tuple[int, int]:
            dpi_scale = float(self._get_window_scaling() or 1.0)
            total_h = parent.winfo_height() / dpi_scale
            out_h = out_outer.winfo_height() / dpi_scale if out_outer.winfo_height() > 10 else 210
            max_h = max(160, min(420, int(total_h - out_h - 115))) if total_h > 380 else 360
            return (140, max_h)

        def _commit_int_src_h(new_h: int) -> None:
            min_h, max_h = _int_src_bounds()
            new_h = max(min_h, min(max_h, new_h))
            self._int_src_height = new_h
            self.int_src_outer.configure(height=new_h)
            self.cfg["int_src_height"] = new_h
            _save_config(self.cfg)

        self.int_src_sash = self._make_v_drag_sash(
            parent,
            get_height=lambda: self._int_src_height,
            get_bounds=_int_src_bounds,
            on_commit=_commit_int_src_h,
        )
        self.int_src_sash.grid(row=1, column=0, padx=8, pady=1, sticky="ew")

        # 2. Integrated Library Output Config (natural height — never clipped!)
        out_outer, out_body = self._make_section(parent, "Integrated Library Output")
        out_outer.grid(row=2, column=0, padx=8, pady=0, sticky="ew")
        out_body.grid_columnconfigure(0, weight=1)

        form = ctk.CTkFrame(out_body, fg_color="transparent")
        form.grid(row=0, column=0, padx=8, pady=8, sticky="ew")
        form.grid_columnconfigure(1, weight=1)

        # Custom Output Name
        ctk.CTkLabel(
            form,
            text="Library Name",
            width=86,
            anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(0, 8), pady=(0, 6), sticky="w")

        self.int_name_var = ctk.StringVar(value="Custom_Integrated_Lib")
        self.int_name_var.trace_add("write", lambda *_a: self._update_integrate_preview_text())
        ctk.CTkEntry(
            form,
            textvariable=self.int_name_var,
            placeholder_text="Enter custom library name (e.g. Wattmeter_CT)...",
            height=28,
            corner_radius=2,
            border_width=1,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=12),
        ).grid(row=0, column=1, columnspan=3, pady=(0, 6), sticky="ew")

        # Output Folder
        ctk.CTkLabel(
            form,
            text="Output Folder",
            width=86,
            anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_SECONDARY,
        ).grid(row=1, column=0, padx=(0, 8), pady=(0, 6), sticky="w")

        self.int_dir_var = ctk.StringVar(value=str(self.integrate_output_dir))
        ctk.CTkEntry(
            form,
            textvariable=self.int_dir_var,
            height=28,
            corner_radius=2,
            border_width=1,
            state="readonly",
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_MONO, size=11),
        ).grid(row=1, column=1, padx=(0, 6), pady=(0, 6), sticky="ew")

        ctk.CTkButton(
            form,
            text="...",
            width=34,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._choose_integrate_dir,
        ).grid(row=1, column=2, padx=(0, 4), pady=(0, 6))

        ctk.CTkButton(
            form,
            text="Open",
            width=56,
            height=28,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
            command=self._open_integrate_dir,
        ).grid(row=1, column=3, pady=(0, 6))

        # Live generated filenames preview
        self.lbl_int_files_preview = ctk.CTkLabel(
            form,
            text="",
            font=ctk.CTkFont(family=FONT_MONO, size=10),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.lbl_int_files_preview.grid(row=2, column=1, columnspan=3, pady=(0, 8), sticky="ew")
        self._update_integrate_preview_text()

        # Generate Button
        self.btn_int_generate = ctk.CTkButton(
            form,
            text="Generate Integrated Library  (.LibPkg + .IntLib)",
            height=34,
            corner_radius=2,
            fg_color=BG_BTN_DISABLED,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(family=FONT_UI, size=12, weight="bold"),
            state="disabled",
            command=self._start_integrate,
        )
        self.btn_int_generate.grid(row=3, column=0, columnspan=4, sticky="ew")

        # Extraction & Build Progress Bar + Live Stage Label
        prog_wrap = ctk.CTkFrame(form, fg_color="transparent")
        prog_wrap.grid(row=4, column=0, columnspan=4, pady=(8, 0), sticky="ew")
        prog_wrap.grid_columnconfigure(0, weight=1)

        self.int_progress_lbl = ctk.CTkLabel(
            prog_wrap,
            text="Ready — Add .IntLib files above to integrate",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.int_progress_lbl.grid(row=0, column=0, sticky="ew")

        self.int_progress_pct = ctk.CTkLabel(
            prog_wrap,
            text="0%",
            font=ctk.CTkFont(family=FONT_MONO, size=10, weight="bold"),
            text_color=TEXT_MUTED,
            anchor="e",
        )
        self.int_progress_pct.grid(row=0, column=1, padx=(8, 0), sticky="e")

        self.int_progress_bar = ctk.CTkProgressBar(
            prog_wrap,
            height=8,
            corner_radius=1,
            fg_color=BG_INPUT,
            progress_color=ALTIUM_BLUE,
            border_width=1,
            border_color=BORDER_PANEL,
        )
        self.int_progress_bar.set(0.0)
        self.int_progress_bar.grid(row=1, column=0, columnspan=2, pady=(3, 0), sticky="ew")

        # Matching Altium Blue vertical slider between Output Config & Generated Packages
        self.int_out_sash = self._make_v_drag_sash(
            parent,
            get_height=lambda: self._int_src_height,
            get_bounds=_int_src_bounds,
            on_commit=_commit_int_src_h,
        )
        self.int_out_sash.grid(row=3, column=0, padx=8, pady=1, sticky="ew")

        # 3. Integration Output Log
        log_outer, log_body = self._make_section(parent, "Generated Packages")
        log_outer.grid(row=4, column=0, padx=8, pady=(0, 6), sticky="nsew")
        log_outer.grid_rowconfigure(1, weight=1)
        log_body.grid_rowconfigure(0, weight=1)
        log_body.grid_columnconfigure(0, weight=1)

        self.int_log_scroll = ctk.CTkScrollableFrame(
            log_body,
            height=110,
            fg_color=BG_INPUT,
            corner_radius=0,
        )
        self.int_log_scroll.grid(row=0, column=0, padx=6, pady=6, sticky="nsew")
        self.int_log_scroll.grid_columnconfigure(0, weight=1)

        self.empty_int_log = ctk.CTkLabel(
            self.int_log_scroll,
            text="Generated .LibPkg and .IntLib packages will appear here.",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_MUTED,
        )
        self.empty_int_log.pack(pady=24)

        self._render_integrate_list()

    def _update_integrate_preview_text(self) -> None:
        clean = sanitize_library_name(self.int_name_var.get(), fallback="Integrated_Library")
        self.lbl_int_files_preview.configure(
            text=f"Outputs:  {clean}.LibPkg  •  {clean}.IntLib  •  {clean}.SchLib  •  {clean}.PcbLib"
        )

    def _integrate_add_files(self) -> None:
        chosen = filedialog.askopenfilenames(
            initialdir=str(self.output_dir),
            title="Select .IntLib Files to Integrate",
            filetypes=[("Altium Integrated Library", "*.IntLib;*.intlib"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        self._load_intlib_paths([Path(p) for p in chosen])

    def _integrate_add_folder(self) -> None:
        folder = filedialog.askdirectory(
            initialdir=str(self.output_dir),
            title="Select Folder Containing .IntLib Files",
        )
        if not folder:
            return
        folder_path = Path(folder)
        files = sorted(
            p for p in folder_path.iterdir()
            if p.is_file() and p.suffix.lower() == ".intlib"
        )
        if not files:
            self._set_status(f"No .IntLib files found in {folder_path.name}", STATUS_WARN)
            return
        # Auto-suggest folder name as custom library name if still default
        if self.int_name_var.get().strip() in ("", "Custom_Integrated_Lib"):
            self.int_name_var.set(sanitize_library_name(folder_path.name))
        self._load_intlib_paths(files)

    def _load_intlib_paths(self, new_paths: list[Path]) -> None:
        existing = {item.path.resolve() for item in self._integrate_items}
        to_inspect = [p for p in new_paths if p.resolve() not in existing]
        if not to_inspect:
            self._set_status("Selected files are already in the list", STATUS_WARN)
            return

        self._set_status(f"Inspecting {len(to_inspect)} .IntLib file(s)...", ALTIUM_BLUE_HOVER)

        def worker() -> None:
            infos = [inspect_intlib(p) for p in to_inspect]
            self._safe_after(0, lambda: self._on_intlibs_inspected(infos))

        threading.Thread(target=worker, daemon=True).start()

    def _on_intlibs_inspected(self, infos: list[IntLibFileInfo]) -> None:
        self._integrate_items.extend(infos)
        self._render_integrate_list()
        total_c = sum(i.component_count for i in self._integrate_items)
        self._set_status(
            f"Loaded {len(self._integrate_items)} libraries ({total_c} components total)",
            STATUS_OK,
        )

    def _integrate_remove(self, target_path: Path) -> None:
        self._integrate_items = [i for i in self._integrate_items if i.path != target_path]
        self._render_integrate_list()

    def _integrate_clear(self) -> None:
        self._integrate_items.clear()
        self._render_integrate_list()

    def _render_integrate_list(self) -> None:
        for w in self.int_list_scroll.winfo_children():
            w.destroy()

        valid_items = [i for i in self._integrate_items if not i.error]
        total_comps = sum(i.component_count for i in valid_items)
        self.lbl_int_summary.configure(
            text=f"{len(self._integrate_items)} files  •  {total_comps} components"
        )
        can_gen = bool(valid_items) and not self.is_busy
        self.btn_int_generate.configure(
            state="normal" if can_gen else "disabled",
            fg_color=ALTIUM_BLUE if can_gen else BG_BTN_DISABLED,
            text_color="#FFFFFF" if can_gen else TEXT_MUTED,
        )
        if valid_items and not self.is_busy:
            self.int_progress_lbl.configure(
                text=f"Ready — {len(valid_items)} libraries ({total_comps} components) queued",
                text_color=TEXT_SECONDARY,
            )
            self.int_progress_pct.configure(text="0%", text_color=TEXT_MUTED)
            self.int_progress_bar.configure(progress_color=ALTIUM_BLUE)
            self.int_progress_bar.set(0.0)
        elif not self._integrate_items:
            self.int_progress_lbl.configure(
                text="Ready — Add .IntLib files above to integrate",
                text_color=TEXT_MUTED,
            )
            self.int_progress_pct.configure(text="0%", text_color=TEXT_MUTED)
            self.int_progress_bar.set(0.0)

        if not self._integrate_items:
            ctk.CTkLabel(
                self.int_list_scroll,
                text="Click '+ Add .IntLib Files...' or 'Add Folder...' to select libraries to merge.",
                font=ctk.CTkFont(family=FONT_UI, size=11),
                text_color=TEXT_MUTED,
            ).pack(pady=36)
            return

        for idx, info in enumerate(self._integrate_items):
            bg = BG_PANEL if idx % 2 == 0 else BG_ROW_ALT
            row = ctk.CTkFrame(self.int_list_scroll, fg_color=bg, corner_radius=1, height=28)
            row.pack(fill="x", padx=1, pady=1)
            row.grid_columnconfigure(1, weight=1)

            status_dot = "●" if not info.error else "✕"
            dot_col = STATUS_OK if not info.error else STATUS_ERR

            ctk.CTkLabel(
                row,
                text=status_dot,
                font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
                text_color=dot_col,
                width=18,
            ).grid(row=0, column=0, padx=(6, 2), pady=3)

            if info.error:
                detail = f"{info.path.name}   —   Error: {info.error}"
            else:
                names_preview = ", ".join(info.component_names[:3])
                if len(info.component_names) > 3:
                    names_preview += f" (+{len(info.component_names) - 3})"
                detail = f"{info.path.name}   —   {info.component_count} comp ({names_preview})"

            ctk.CTkLabel(
                row,
                text=detail,
                font=ctk.CTkFont(family=FONT_UI, size=11),
                text_color=TEXT_PRIMARY if not info.error else STATUS_ERR,
                anchor="w",
            ).grid(row=0, column=1, padx=4, pady=3, sticky="ew")

            ctk.CTkLabel(
                row,
                text=f"{info.size_kb:.0f} KB",
                font=ctk.CTkFont(family=FONT_MONO, size=10),
                text_color=TEXT_MUTED,
            ).grid(row=0, column=2, padx=8, pady=3)

            ctk.CTkButton(
                row,
                text="×",
                width=24,
                height=20,
                corner_radius=2,
                fg_color="transparent",
                hover_color="#5A2A2A",
                text_color=TEXT_SECONDARY,
                font=ctk.CTkFont(family=FONT_UI, size=12, weight="bold"),
                command=lambda p=info.path: self._integrate_remove(p),
            ).grid(row=0, column=3, padx=(0, 6), pady=3)

    def _choose_integrate_dir(self) -> None:
        chosen = filedialog.askdirectory(
            initialdir=str(self.integrate_output_dir),
            title="Select Integrated Library Output Folder",
        )
        if chosen:
            self.integrate_output_dir = Path(chosen)
            self.integrate_output_dir.mkdir(parents=True, exist_ok=True)
            self.int_dir_var.set(str(self.integrate_output_dir))
            self.cfg["integrate_output_dir"] = str(self.integrate_output_dir)
            _save_config(self.cfg)

    def _open_integrate_dir(self) -> None:
        self.integrate_output_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self.integrate_output_dir))

    def _start_integrate(self) -> None:
        if self.is_busy:
            return
        valid_paths = [i.path for i in self._integrate_items if not i.error]
        if not valid_paths:
            self._set_status("No valid .IntLib files selected", STATUS_WARN)
            return
        custom_name = self.int_name_var.get().strip()
        if not custom_name:
            self._set_status("Enter a custom library name first", STATUS_WARN)
            return

        out_dir = self.integrate_output_dir
        self._set_busy(True, f"Integrating {len(valid_paths)} libraries into '{custom_name}'...")
        self.btn_int_generate.configure(state="disabled", fg_color=BG_BTN_DISABLED, text_color=TEXT_MUTED)
        self.int_progress_bar.configure(progress_color=ALTIUM_BLUE)
        self.int_progress_bar.set(0.02)
        self.int_progress_pct.configure(text="2%", text_color=ALTIUM_BLUE_HOVER)
        self.int_progress_lbl.configure(
            text=f"Starting integration of {len(valid_paths)} libraries...",
            text_color=ALTIUM_BLUE_HOVER,
        )

        def on_progress(frac: float, msg: str) -> None:
            self._safe_after(0, lambda f=frac, m=msg: self._on_integrate_progress(f, m))

        def worker() -> None:
            try:
                res = integrate_intlibs(
                    valid_paths,
                    out_dir,
                    custom_name,
                    progress=on_progress,
                )
                self._safe_after(0, lambda: self._on_integrate_done(res))
            except Exception as exc:
                self._safe_after(0, lambda e=str(exc): self._on_integrate_error(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_integrate_progress(self, frac: float, msg: str) -> None:
        self.int_progress_bar.set(frac)
        self.int_progress_pct.configure(text=f"{int(round(frac * 100))}%", text_color=ALTIUM_BLUE_HOVER)
        self.int_progress_lbl.configure(text=msg, text_color=TEXT_PRIMARY)
        self._set_status(msg, ALTIUM_BLUE_HOVER)

    def _on_integrate_done(self, res: IntegrateResult) -> None:
        self._set_busy(False)
        self.btn_int_generate.configure(state="normal", fg_color=ALTIUM_BLUE, text_color="#FFFFFF")
        size_kb = res.intlib_path.stat().st_size / 1024.0
        done_msg = (
            f"✓ Completed: {res.intlib_path.name} + {res.libpkg_path.name} "
            f"({res.component_count} comp, {res.footprint_count} fp, {res.model_3d_count} 3D, {size_kb:.0f} KB)"
        )
        self.int_progress_bar.configure(progress_color=STATUS_OK)
        self.int_progress_bar.set(1.0)
        self.int_progress_pct.configure(text="100%", text_color=STATUS_OK)
        self.int_progress_lbl.configure(text=done_msg, text_color=STATUS_OK)
        self._set_status(done_msg, STATUS_OK)

        if self.empty_int_log.winfo_exists():
            self.empty_int_log.destroy()

        bg = BG_PANEL if self._integrate_log_count % 2 == 0 else BG_ROW_ALT
        self._integrate_log_count += 1

        existing_rows = self.int_log_scroll.pack_slaves()
        row = ctk.CTkFrame(self.int_log_scroll, fg_color=bg, corner_radius=1, height=28)
        if existing_rows:
            row.pack(fill="x", padx=1, pady=1, before=existing_rows[0])
        else:
            row.pack(fill="x", padx=1, pady=1)
        row.grid_columnconfigure(1, weight=1)

        ts = datetime.now().strftime("%H:%M:%S")
        ctk.CTkLabel(
            row,
            text=ts,
            font=ctk.CTkFont(family=FONT_MONO, size=10),
            text_color=TEXT_MUTED,
            width=58,
            anchor="w",
        ).grid(row=0, column=0, padx=(8, 4), pady=4)

        ctk.CTkLabel(
            row,
            text=(
                f"{res.intlib_path.name} + {res.libpkg_path.name}   "
                f"({res.component_count} Comp / {res.footprint_count} FP / {res.model_3d_count} 3D, {size_kb:.0f} KB)"
            ),
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).grid(row=0, column=1, padx=4, pady=4, sticky="ew")

        ctk.CTkButton(
            row,
            text="LibPkg",
            width=54,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            command=lambda p=res.libpkg_path: self._reveal_in_explorer(p),
        ).grid(row=0, column=2, padx=(4, 4), pady=3)

        ctk.CTkButton(
            row,
            text="IntLib",
            width=54,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            command=lambda p=res.intlib_path: self._reveal_in_explorer(p),
        ).grid(row=0, column=3, padx=(0, 6), pady=3)

    def _on_integrate_error(self, msg: str) -> None:
        self._set_busy(False)
        valid_items = [i for i in self._integrate_items if not i.error]
        can_gen = bool(valid_items)
        self.btn_int_generate.configure(
            state="normal" if can_gen else "disabled",
            fg_color=ALTIUM_BLUE if can_gen else BG_BTN_DISABLED,
            text_color="#FFFFFF" if can_gen else TEXT_MUTED,
        )
        self.int_progress_bar.configure(progress_color=STATUS_ERR)
        self.int_progress_pct.configure(text="ERR", text_color=STATUS_ERR)
        self.int_progress_lbl.configure(text=f"✕ Failed: {msg}", text_color=STATUS_ERR)
        self._set_status(f"Integration failed: {msg}", STATUS_ERR)

    # ==================================================================
    # TAB 3: ATTACH 3D (.STEP / .STP -> EXISTING .IntLib WITH LIVE ALIGNMENT)
    # ==================================================================
    def _build_attach3d_page(self, parent: ctk.CTkFrame) -> None:
        parent.grid_columnconfigure(0, weight=0)
        parent.grid_columnconfigure(1, weight=1)
        parent.grid_rowconfigure(0, weight=1)

        left_col = ctk.CTkFrame(parent, fg_color="transparent", width=448)
        left_col.grid(row=0, column=0, padx=(8, 4), pady=8, sticky="ns")
        left_col.grid_propagate(False)
        left_col.grid_columnconfigure(0, weight=1)
        left_col.grid_rowconfigure(1, weight=1)

        # 1. Source Files Card
        files_outer, files_body = self._make_section(left_col, "Source Files")
        files_outer.grid(row=0, column=0, pady=(0, 6), sticky="ew")
        files_body.grid_columnconfigure(1, weight=1)

        # .IntLib row
        ctk.CTkLabel(
            files_body, text=".IntLib", width=56, anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11), text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, padx=(8, 4), pady=(8, 4), sticky="w")
        self.a3d_intlib_var = ctk.StringVar(value="")
        ctk.CTkEntry(
            files_body, textvariable=self.a3d_intlib_var, height=26, corner_radius=2,
            border_width=1, state="readonly", fg_color=BG_INPUT, border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=10),
        ).grid(row=0, column=1, padx=(0, 4), pady=(8, 4), sticky="ew")
        ctk.CTkButton(
            files_body, text="Browse", width=58, height=26, corner_radius=2,
            border_width=1, border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=self._a3d_pick_intlib,
        ).grid(row=0, column=2, padx=(0, 8), pady=(8, 4))

        # Footprint selector row
        ctk.CTkLabel(
            files_body, text="Footprint", width=56, anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11), text_color=TEXT_SECONDARY,
        ).grid(row=1, column=0, padx=(8, 4), pady=(0, 4), sticky="w")
        self.a3d_fp_var = ctk.StringVar(value="(Select .IntLib first)")
        self.a3d_fp_menu = ctk.CTkOptionMenu(
            files_body, variable=self.a3d_fp_var, values=["(Select .IntLib first)"],
            height=24, corner_radius=2, fg_color=BG_INPUT, button_color=BG_BTN,
            button_hover_color=BG_BTN_HOVER, dropdown_fg_color=BG_PANEL,
            dropdown_hover_color=ALTIUM_BLUE, text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10), command=self._a3d_on_fp_selected,
        )
        self.a3d_fp_menu.grid(row=1, column=1, columnspan=2, padx=(0, 8), pady=(0, 4), sticky="ew")

        # .STEP row
        ctk.CTkLabel(
            files_body, text=".STEP", width=56, anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11), text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, padx=(8, 4), pady=(0, 4), sticky="w")
        self.a3d_step_var = ctk.StringVar(value="")
        ctk.CTkEntry(
            files_body, textvariable=self.a3d_step_var, height=26, corner_radius=2,
            border_width=1, state="readonly", fg_color=BG_INPUT, border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=10),
        ).grid(row=2, column=1, padx=(0, 4), pady=(0, 4), sticky="ew")
        ctk.CTkButton(
            files_body, text="Browse", width=58, height=26, corner_radius=2,
            border_width=1, border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=self._a3d_pick_step,
        ).grid(row=2, column=2, padx=(0, 8), pady=(0, 4))

        # Output .IntLib row
        ctk.CTkLabel(
            files_body, text="Output", width=56, anchor="w",
            font=ctk.CTkFont(family=FONT_UI, size=11), text_color=TEXT_SECONDARY,
        ).grid(row=3, column=0, padx=(8, 4), pady=(0, 8), sticky="w")
        self.a3d_out_var = ctk.StringVar(value="")
        ctk.CTkEntry(
            files_body, textvariable=self.a3d_out_var, height=26, corner_radius=2,
            border_width=1, state="readonly", fg_color=BG_INPUT, border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=10),
        ).grid(row=3, column=1, padx=(0, 4), pady=(0, 8), sticky="ew")
        ctk.CTkButton(
            files_body, text="Save As", width=58, height=26, corner_radius=2,
            border_width=1, border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10),
            command=self._a3d_pick_output,
        ).grid(row=3, column=2, padx=(0, 8), pady=(0, 8))

        # 2. 3D Alignment Controls Card
        align_outer, align_body = self._make_section(left_col, "3D Alignment (Rotation & Offset)")
        align_outer.grid(row=1, column=0, sticky="nsew")
        align_outer.grid_rowconfigure(1, weight=1)
        align_body.grid_columnconfigure(0, weight=1)

        ctrl = ctk.CTkFrame(align_body, fg_color="transparent")
        ctrl.grid(row=0, column=0, padx=8, pady=8, sticky="ew")
        ctrl.grid_columnconfigure(2, weight=1)

        self._a3d_vars: dict[str, ctk.StringVar] = {
            "rx": ctk.StringVar(value="0"),
            "ry": ctk.StringVar(value="0"),
            "rz": ctk.StringVar(value="0"),
            "ox": ctk.StringVar(value="0.00"),
            "oy": ctk.StringVar(value="0.00"),
            "oz": ctk.StringVar(value="0.00"),
        }

        def _make_rot_row(row_idx: int, label: str, key: str) -> None:
            ctk.CTkLabel(
                ctrl, text=label, width=78, anchor="w",
                font=ctk.CTkFont(family=FONT_UI, size=11), text_color=TEXT_SECONDARY,
            ).grid(row=row_idx, column=0, pady=3, sticky="w")
            ctk.CTkButton(
                ctrl, text="-90°", width=44, height=24, corner_radius=2, border_width=1,
                border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
                text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10),
                command=lambda k=key: self._a3d_nudge(k, -90.0, is_rot=True),
            ).grid(row=row_idx, column=1, padx=(0, 4), pady=3)
            ent = ctk.CTkEntry(
                ctrl, textvariable=self._a3d_vars[key], height=24, corner_radius=2,
                border_width=1, fg_color=BG_INPUT, border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY, justify="center",
                font=ctk.CTkFont(family=FONT_MONO, size=11),
            )
            ent.grid(row=row_idx, column=2, padx=2, pady=3, sticky="ew")
            ent.bind("<Return>", lambda _e: self._a3d_render(hq=True))
            ent.bind("<FocusOut>", lambda _e: self._a3d_render(hq=True))
            ctk.CTkButton(
                ctrl, text="+90°", width=44, height=24, corner_radius=2, border_width=1,
                border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
                text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10),
                command=lambda k=key: self._a3d_nudge(k, 90.0, is_rot=True),
            ).grid(row=row_idx, column=3, padx=(4, 0), pady=3)

        def _make_off_row(row_idx: int, label: str, key: str) -> None:
            ctk.CTkLabel(
                ctrl, text=label, width=78, anchor="w",
                font=ctk.CTkFont(family=FONT_UI, size=11), text_color=TEXT_SECONDARY,
            ).grid(row=row_idx, column=0, pady=3, sticky="w")
            left_b = ctk.CTkFrame(ctrl, fg_color="transparent")
            left_b.grid(row=row_idx, column=1, padx=(0, 4), pady=3)
            for b_i, step in enumerate((-0.5, -0.1)):
                ctk.CTkButton(
                    left_b, text=f"{step:g}", width=34, height=24, corner_radius=2, border_width=1,
                    border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
                    text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=10),
                    command=lambda k=key, s=step: self._a3d_nudge(k, s, is_rot=False),
                ).grid(row=0, column=b_i, padx=1)
            ent = ctk.CTkEntry(
                ctrl, textvariable=self._a3d_vars[key], height=24, corner_radius=2,
                border_width=1, fg_color=BG_INPUT, border_color=BORDER_INPUT,
                text_color=TEXT_PRIMARY, justify="center",
                font=ctk.CTkFont(family=FONT_MONO, size=11),
            )
            ent.grid(row=row_idx, column=2, padx=2, pady=3, sticky="ew")
            ent.bind("<Return>", lambda _e: self._a3d_render(hq=True))
            ent.bind("<FocusOut>", lambda _e: self._a3d_render(hq=True))
            right_b = ctk.CTkFrame(ctrl, fg_color="transparent")
            right_b.grid(row=row_idx, column=3, padx=(4, 0), pady=3)
            for b_i, step in enumerate((0.1, 0.5)):
                ctk.CTkButton(
                    right_b, text=f"+{step:g}", width=34, height=24, corner_radius=2, border_width=1,
                    border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
                    text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_MONO, size=10),
                    command=lambda k=key, s=step: self._a3d_nudge(k, s, is_rot=False),
                ).grid(row=0, column=b_i, padx=1)

        _make_rot_row(0, "Rot X (deg)", "rx")
        _make_rot_row(1, "Rot Y (deg)", "ry")
        _make_rot_row(2, "Rot Z (deg)", "rz")
        _make_off_row(3, "Offset X (mm)", "ox")
        _make_off_row(4, "Offset Y (mm)", "oy")
        _make_off_row(5, "Standoff Z", "oz")

        # Quick alignment helper buttons
        quick_row = ctk.CTkFrame(align_body, fg_color="transparent")
        quick_row.grid(row=1, column=0, padx=8, pady=(2, 6), sticky="ew")
        quick_row.grid_columnconfigure((0, 1, 2), weight=1)
        ctk.CTkButton(
            quick_row, text="Auto Center XY", height=25, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=self._a3d_auto_center_xy,
        ).grid(row=0, column=0, padx=(0, 3), sticky="ew")
        ctk.CTkButton(
            quick_row, text="Snap Z = 0", height=25, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=self._a3d_snap_z_board,
        ).grid(row=0, column=1, padx=3, sticky="ew")
        ctk.CTkButton(
            quick_row, text="Reset", height=25, corner_radius=2, border_width=1,
            border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=BG_BTN_HOVER,
            text_color=TEXT_SECONDARY, font=ctk.CTkFont(family=FONT_UI, size=10),
            command=self._a3d_reset_transform,
        ).grid(row=0, column=2, padx=(3, 0), sticky="ew")

        self.a3d_replace_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            align_body, text="Replace existing 3D model on footprint",
            variable=self.a3d_replace_var, checkbox_width=15, checkbox_height=15,
            corner_radius=2, border_width=1, fg_color=ALTIUM_BLUE, hover_color=ALTIUM_BLUE_HOVER,
            border_color=BORDER_INPUT, font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, padx=8, pady=(2, 8), sticky="w")

        self.btn_a3d_save = ctk.CTkButton(
            align_body,
            text="Attach 3D & Save .IntLib",
            height=34,
            corner_radius=2,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=12, weight="bold"),
            state="disabled",
            command=self._a3d_start_attach,
        )
        self.btn_a3d_save.grid(row=3, column=0, padx=8, pady=(0, 6), sticky="ew")

        self.lbl_a3d_status = ctk.CTkLabel(
            align_body,
            text="Select an .IntLib and a .STEP file to align and embed.",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_MUTED,
            anchor="w",
            wraplength=420,
            justify="left",
        )
        self.lbl_a3d_status.grid(row=4, column=0, padx=8, pady=(0, 8), sticky="ew")

        # 3. Right Column: Live 3D STEP + PCB Footprint Alignment Viewport
        vp_outer, vp_body = self._make_section(parent, "Live 3D + Footprint Alignment Preview")
        vp_outer.grid(row=0, column=1, padx=(4, 8), pady=8, sticky="nsew")
        vp_outer.grid_rowconfigure(1, weight=1)
        vp_body.grid_columnconfigure(0, weight=1)
        vp_body.grid_rowconfigure(1, weight=1)

        cam_bar = ctk.CTkFrame(vp_body, fg_color="transparent")
        cam_bar.grid(row=0, column=0, padx=8, pady=(6, 4), sticky="ew")
        cam_bar.grid_columnconfigure(5, weight=1)

        for c_i, (cam_lbl, yaw_v, pitch_v) in enumerate(
            [
                ("Iso", -38.0, 32.0),
                ("Top", 0.0, 89.0),
                ("Bot", 0.0, -89.0),
                ("Front", 0.0, 4.0),
                ("Side", -90.0, 4.0),
            ]
        ):
            ctk.CTkButton(
                cam_bar, text=cam_lbl, width=44, height=22, corner_radius=2, border_width=1,
                border_color=BORDER_INPUT, fg_color=BG_BTN, hover_color=ALTIUM_BLUE,
                text_color=TEXT_PRIMARY, font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
                command=lambda y=yaw_v, p=pitch_v: self._a3d_set_camera(y, p),
            ).grid(row=0, column=c_i, padx=(0, 4))

        self.lbl_a3d_dims = ctk.CTkLabel(
            cam_bar, text="Left: Rotate  •  Right: Pan  •  Scroll: Zoom", anchor="e",
            font=ctk.CTkFont(family=FONT_MONO, size=10), text_color=TEXT_SECONDARY,
        )
        self.lbl_a3d_dims.grid(row=0, column=5, sticky="e")

        self.a3d_canvas = tk.Canvas(
            vp_body, bg="#222428", bd=0, highlightthickness=1,
            highlightbackground=BORDER_INPUT, cursor="fleur",
        )
        self.a3d_canvas.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")
        self.a3d_canvas.bind("<ButtonPress-1>", self._a3d_on_press)
        self.a3d_canvas.bind("<B1-Motion>", self._a3d_on_drag)
        self.a3d_canvas.bind("<ButtonRelease-1>", self._a3d_on_release)
        self.a3d_canvas.bind("<ButtonPress-3>", self._a3d_on_pan_press)
        self.a3d_canvas.bind("<B3-Motion>", self._a3d_on_pan_drag)
        self.a3d_canvas.bind("<ButtonRelease-3>", self._a3d_on_pan_release)
        self.a3d_canvas.bind("<ButtonPress-2>", self._a3d_on_pan_press)
        self.a3d_canvas.bind("<B2-Motion>", self._a3d_on_pan_drag)
        self.a3d_canvas.bind("<ButtonRelease-2>", self._a3d_on_pan_release)
        self.a3d_canvas.bind("<Double-Button-1>", lambda _e: self._a3d_set_camera(-38.0, 32.0))
        self.a3d_canvas.bind("<MouseWheel>", self._a3d_on_wheel)
        self.a3d_canvas.bind("<Configure>", self._a3d_on_configure)

    def _a3d_get_transform(self) -> tuple[float, float, float, float, float, float]:
        def _f(k: str) -> float:
            try:
                return float(self._a3d_vars[k].get().strip())
            except Exception:
                return 0.0
        return (_f("rx"), _f("ry"), _f("rz"), _f("ox"), _f("oy"), _f("oz"))

    def _a3d_nudge(self, key: str, delta: float, *, is_rot: bool) -> None:
        try:
            cur = float(self._a3d_vars[key].get().strip())
        except Exception:
            cur = 0.0
        nxt = ((cur + delta) % 360.0) if is_rot else (cur + delta)
        self._a3d_vars[key].set(f"{nxt:g}" if is_rot else f"{nxt:.2f}")
        self._a3d_render(hq=True)

    def _a3d_auto_center_xy(self) -> None:
        if self._a3d_raw_mesh is None:
            return
        rx, ry, rz, _, _, _ = self._a3d_get_transform()
        xmin, xmax, ymin, ymax, _, _ = compute_rotated_mesh_bounds_mm(self._a3d_raw_mesh, rx, ry, rz)
        mesh_cx = (xmin + xmax) * 0.5
        mesh_cy = (ymin + ymax) * 0.5
        pad_cx, pad_cy = (
            self._a3d_selected_fp.pad_center_mm if self._a3d_selected_fp else (0.0, 0.0)
        )
        self._a3d_vars["ox"].set(f"{pad_cx - mesh_cx:.2f}")
        self._a3d_vars["oy"].set(f"{pad_cy - mesh_cy:.2f}")
        self._a3d_render(hq=True)

    def _a3d_snap_z_board(self) -> None:
        if self._a3d_raw_mesh is None:
            return
        rx, ry, rz, _, _, _ = self._a3d_get_transform()
        _, _, _, _, zmin, _ = compute_rotated_mesh_bounds_mm(self._a3d_raw_mesh, rx, ry, rz)
        self._a3d_vars["oz"].set(f"{-zmin:.2f}")
        self._a3d_render(hq=True)

    def _a3d_reset_transform(self) -> None:
        for k, v in (("rx", "0"), ("ry", "0"), ("rz", "0"), ("ox", "0.00"), ("oy", "0.00"), ("oz", "0.00")):
            self._a3d_vars[k].set(v)
        self._a3d_render(hq=True)

    def _a3d_set_camera(self, yaw: float, pitch: float) -> None:
        if self._a3d_zoom_anim_after:
            try:
                self.after_cancel(self._a3d_zoom_anim_after)
            except Exception:
                pass
            self._a3d_zoom_anim_after = None
        self._a3d_yaw = yaw
        self._a3d_pitch = pitch
        self._a3d_zoom = 1.0
        self._a3d_zoom_target = 1.0
        self._a3d_pan_x = 0.0
        self._a3d_pan_y = 0.0
        self._a3d_render(hq=True)

    def _a3d_sync_save_btn(self) -> None:
        ready = bool(self._a3d_intlib_path and self._a3d_step_path and self._a3d_selected_fp)
        self.btn_a3d_save.configure(
            state="normal" if ready else "disabled",
            fg_color=ALTIUM_BLUE if ready else BG_BTN_DISABLED,
            text_color="#FFFFFF" if ready else TEXT_MUTED,
        )

    def _a3d_pick_intlib(self) -> None:
        chosen = filedialog.askopenfilename(
            initialdir=str(self.output_dir),
            title="Select Target .IntLib File",
            filetypes=[("Altium Integrated Library", "*.IntLib;*.intlib"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        self._a3d_load_intlib(Path(chosen))

    def _a3d_load_intlib(self, path: Path) -> None:
        self._a3d_intlib_path = path
        self._a3d_output_path = path
        self.a3d_intlib_var.set(str(path))
        self.a3d_out_var.set(str(path))
        self.lbl_a3d_status.configure(text=f"Inspecting {path.name}...", text_color=ALTIUM_BLUE_HOVER)

        def worker() -> None:
            try:
                fps = inspect_intlib_for_3d(path)
                self._safe_after(0, lambda f=fps: self._a3d_on_intlib_loaded(f))
            except Exception as exc:
                err = str(exc)
                self._safe_after(0, lambda m=err: self.lbl_a3d_status.configure(text=f"Error: {m}", text_color=STATUS_ERR))

        threading.Thread(target=worker, daemon=True).start()

    def _a3d_on_intlib_loaded(self, fps: list[IntLibFootprintSummary]) -> None:
        self._a3d_footprints = fps
        self._a3d_selected_fp = fps[0]
        labels = [
            f"{fp.footprint_name}  ({fp.pad_count} Pads, {fp.existing_3d_count} 3D)"
            for fp in fps
        ]
        self.a3d_fp_menu.configure(values=labels)
        self.a3d_fp_var.set(labels[0])
        self.lbl_a3d_status.configure(
            text=f"Loaded {len(fps)} footprint(s) from {self._a3d_intlib_path.name}.",
            text_color=STATUS_OK,
        )
        self._a3d_sync_save_btn()
        self._a3d_render(hq=True)

    def _a3d_on_fp_selected(self, label: str) -> None:
        for fp in self._a3d_footprints:
            if label.startswith(fp.footprint_name):
                self._a3d_selected_fp = fp
                break
        self._a3d_render(hq=True)

    def _a3d_pick_step(self) -> None:
        chosen = filedialog.askopenfilename(
            initialdir=str(self.output_dir),
            title="Select 3D STEP Model (.STEP / .STP)",
            filetypes=[("3D STEP Model", "*.step;*.stp;*.STEP;*.STP"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        self._a3d_load_step(Path(chosen))

    def _a3d_load_step(self, path: Path) -> None:
        self._a3d_step_path = path
        self.a3d_step_var.set(str(path))
        self.lbl_a3d_status.configure(text=f"Tessellating {path.name}...", text_color=ALTIUM_BLUE_HOVER)

        def worker() -> None:
            try:
                raw_bytes = path.read_bytes()
                mesh = tessellate_step_raw_mm(raw_bytes)
                self._safe_after(0, lambda m=mesh: self._a3d_on_step_loaded(m))
            except Exception as exc:
                err = str(exc)
                self._safe_after(0, lambda m=err: self.lbl_a3d_status.configure(text=f"STEP error: {m}", text_color=STATUS_ERR))

        threading.Thread(target=worker, daemon=True).start()

    def _a3d_on_step_loaded(self, mesh) -> None:
        self._a3d_raw_mesh = mesh
        w, d, h = mesh.size_mm
        self.lbl_a3d_dims.configure(text=f"{w:.2f} × {d:.2f} × {h:.2f} mm")
        self.lbl_a3d_status.configure(
            text=f"Loaded 3D STEP ({w:.2f} × {d:.2f} × {h:.2f} mm). Use Rot/Offset or Auto Center XY & Snap Z = 0.",
            text_color=STATUS_OK,
        )
        self._a3d_sync_save_btn()
        self._a3d_render(hq=True)

    def _a3d_pick_output(self) -> None:
        init_name = self._a3d_intlib_path.name if self._a3d_intlib_path else "Updated_With_3D.IntLib"
        chosen = filedialog.asksaveasfilename(
            initialdir=str(self._a3d_intlib_path.parent if self._a3d_intlib_path else self.output_dir),
            initialfile=init_name,
            title="Save Updated .IntLib As",
            defaultextension=".IntLib",
            filetypes=[("Altium Integrated Library", "*.IntLib")],
        )
        if chosen:
            self._a3d_output_path = Path(chosen)
            self.a3d_out_var.set(str(self._a3d_output_path))

    def _a3d_render(self, *, hq: bool = True) -> None:
        if not hasattr(self, "a3d_canvas") or not self.a3d_canvas.winfo_exists():
            return
        cw = max(160, self.a3d_canvas.winfo_width())
        ch = max(140, self.a3d_canvas.winfo_height())
        rx, ry, rz, ox, oy, oz = self._a3d_get_transform()
        fp = self._a3d_selected_fp
        img = render_3d_with_footprint(
            self._a3d_raw_mesh,
            fp.pads_2d if fp else [],
            fp.tracks_2d if fp else [],
            fp.arcs_2d if fp else [],
            cw,
            ch,
            rot_x_deg=rx,
            rot_y_deg=ry,
            rot_z_deg=rz,
            offset_x_mm=ox,
            offset_y_mm=oy,
            standoff_z_mm=oz,
            yaw_deg=self._a3d_yaw,
            pitch_deg=self._a3d_pitch,
            zoom=self._a3d_zoom,
            pan_x_px=self._a3d_pan_x,
            pan_y_px=self._a3d_pan_y,
            supersample=2 if hq else 1,
        )
        photo = ImageTk.PhotoImage(img)
        if self._a3d_canvas_img_id is not None:
            try:
                self.a3d_canvas.itemconfigure(self._a3d_canvas_img_id, image=photo)
                self.a3d_canvas.coords(self._a3d_canvas_img_id, cw // 2, ch // 2)
            except tk.TclError:
                self._a3d_canvas_img_id = None
        if self._a3d_canvas_img_id is None:
            self.a3d_canvas.delete("all")
            self._a3d_canvas_img_id = self.a3d_canvas.create_image(
                cw // 2, ch // 2, image=photo, anchor="center"
            )
        self._a3d_photo = photo

    def _a3d_on_press(self, event) -> None:
        self._a3d_drag_last = (event.x, event.y)

    def _a3d_on_drag(self, event) -> None:
        if self._a3d_drag_last is None:
            return
        dx = event.x - self._a3d_drag_last[0]
        dy = event.y - self._a3d_drag_last[1]
        self._a3d_drag_last = (event.x, event.y)
        self._a3d_yaw = (self._a3d_yaw + dx * 0.75) % 360.0
        self._a3d_pitch = max(-85.0, min(89.0, self._a3d_pitch + dy * 0.65))
        if self._a3d_drag_after is None:
            self._a3d_drag_after = self.after(16, self._a3d_run_drag)

    def _a3d_run_drag(self) -> None:
        self._a3d_drag_after = None
        self._a3d_render(hq=False)

    def _a3d_on_release(self, _event) -> None:
        self._a3d_drag_last = None
        if self._a3d_hq_after:
            try:
                self.after_cancel(self._a3d_hq_after)
            except Exception:
                pass
        self._a3d_hq_after = self.after(80, lambda: self._a3d_render(hq=True))

    def _a3d_on_pan_press(self, event) -> None:
        self._a3d_pan_last = (event.x, event.y)
        if self._a3d_hq_after:
            try:
                self.after_cancel(self._a3d_hq_after)
            except Exception:
                pass
            self._a3d_hq_after = None

    def _a3d_on_pan_drag(self, event) -> None:
        if self._a3d_pan_last is None:
            return
        dx = event.x - self._a3d_pan_last[0]
        dy = event.y - self._a3d_pan_last[1]
        self._a3d_pan_last = (event.x, event.y)
        self._a3d_pan_x += dx
        self._a3d_pan_y += dy
        if self._a3d_drag_after is None:
            self._a3d_drag_after = self.after(16, self._a3d_run_drag)

    def _a3d_on_pan_release(self, _event) -> None:
        self._a3d_pan_last = None
        if self._a3d_hq_after:
            try:
                self.after_cancel(self._a3d_hq_after)
            except Exception:
                pass
        self._a3d_hq_after = self.after(80, lambda: self._a3d_render(hq=True))

    def _a3d_on_wheel(self, event) -> None:
        if getattr(event, "delta", 0):
            notches = float(event.delta) / 120.0
        else:
            notches = 1.0 if getattr(event, "num", 4) == 4 else -1.0
        self._a3d_zoom_target = max(0.35, min(6.0, self._a3d_zoom_target * (1.14 ** notches)))
        if self._a3d_hq_after:
            try:
                self.after_cancel(self._a3d_hq_after)
            except Exception:
                pass
            self._a3d_hq_after = None
        if self._a3d_zoom_anim_after is None:
            self._a3d_zoom_anim_after = self.after(12, self._a3d_step_zoom)

    def _a3d_step_zoom(self) -> None:
        self._a3d_zoom_anim_after = None
        diff = self._a3d_zoom_target - self._a3d_zoom
        if abs(diff) <= 0.003 * max(1.0, self._a3d_zoom):
            self._a3d_zoom = self._a3d_zoom_target
            self._a3d_render(hq=False)
            self._a3d_hq_after = self.after(90, lambda: self._a3d_render(hq=True))
            return
        self._a3d_zoom += diff * 0.38
        self._a3d_render(hq=False)
        self._a3d_zoom_anim_after = self.after(16, self._a3d_step_zoom)

    def _a3d_on_configure(self, _event=None) -> None:
        if self._a3d_resize_after:
            try:
                self.after_cancel(self._a3d_resize_after)
            except Exception:
                pass
        self._a3d_resize_after = self.after(60, lambda: self._a3d_render(hq=True))

    def _a3d_start_attach(self) -> None:
        if not (self._a3d_intlib_path and self._a3d_step_path and self._a3d_selected_fp):
            return
        out_p = self._a3d_output_path or self._a3d_intlib_path
        rx, ry, rz, ox, oy, oz = self._a3d_get_transform()
        fp_name = self._a3d_selected_fp.footprint_name
        replace_old = bool(self.a3d_replace_var.get())

        self.btn_a3d_save.configure(state="disabled")
        self.lbl_a3d_status.configure(
            text=f"Embedding {self._a3d_step_path.name} into {out_p.name}...",
            text_color=ALTIUM_BLUE_HOVER,
        )
        self._set_status(f"Attaching 3D STEP to {out_p.name}...", ALTIUM_BLUE_HOVER)

        def worker() -> None:
            try:
                res = attach_step_to_intlib(
                    self._a3d_intlib_path,
                    self._a3d_step_path,
                    out_p,
                    footprint_name=fp_name,
                    rot_x_deg=rx,
                    rot_y_deg=ry,
                    rot_z_deg=rz,
                    offset_x_mm=ox,
                    offset_y_mm=oy,
                    standoff_z_mm=oz,
                    replace_existing=replace_old,
                )
                self._safe_after(0, lambda r=res: self._a3d_on_attach_done(r))
            except Exception as exc:
                err = str(exc)
                self._safe_after(0, lambda m=err: self._a3d_on_attach_error(m))

        threading.Thread(target=worker, daemon=True).start()

    def _a3d_on_attach_done(self, res: AttachStepResult) -> None:
        self._a3d_sync_save_btn()
        msg = f"✓ Attached {res.step_name} -> {res.output_path.name} ({res.file_size_kb:.0f} KB)"
        self.lbl_a3d_status.configure(text=msg, text_color=STATUS_OK)
        self._set_status(msg, STATUS_OK)

    def _a3d_on_attach_error(self, msg: str) -> None:
        self._a3d_sync_save_btn()
        self.lbl_a3d_status.configure(text=f"✕ Failed: {msg}", text_color=STATUS_ERR)
        self._set_status(f"Attach 3D failed: {msg}", STATUS_ERR)

    # ------------------------------------------------------------------
    # Clipboard Monitoring
    # ------------------------------------------------------------------
    def _read_clipboard_safe(self) -> str:
        try:
            return str(self.clipboard_get())
        except Exception:
            return ""

    def _init_clipboard_baseline(self) -> None:
        self._last_clipboard_raw = self._read_clipboard_safe()

    def _poll_clipboard(self) -> None:
        try:
            if self.auto_clip_var.get() and not self.is_busy and self._active_tab == "search":
                raw = self._read_clipboard_safe()
                if raw and raw != self._last_clipboard_raw:
                    self._last_clipboard_raw = raw
                    cid = extract_lcsc_id(raw)
                    if cid and cid != self._last_auto_lcsc:
                        self._last_auto_lcsc = cid
                        self.search_var.set(cid)
                        self._start_fetch_lcsc(cid)
        finally:
            self.after(650, self._poll_clipboard)

    def _on_toggle_clipboard(self) -> None:
        self.cfg["auto_clipboard"] = bool(self.auto_clip_var.get())
        _save_config(self.cfg)

    def _on_toggle_sources(self) -> None:
        self.cfg["save_sources"] = bool(self.save_sources_var.get())
        _save_config(self.cfg)

    def _sync_datasheet_dir_visibility(self) -> None:
        if self.save_datasheet_var.get():
            self.ds_dir_row.grid(row=1, column=0, padx=8, pady=(0, 5), sticky="ew")
        else:
            self.ds_dir_row.grid_remove()
        if hasattr(self, "_sync_search_scroll"):
            self.after_idle(self._sync_search_scroll)

    def _on_toggle_save_datasheet(self) -> None:
        self.cfg["save_datasheet"] = bool(self.save_datasheet_var.get())
        _save_config(self.cfg)
        self._sync_datasheet_dir_visibility()

    def _on_toggle_altium_style(self) -> None:
        self.cfg["altium_native_style"] = bool(self.altium_style_var.get())
        _save_config(self.cfg)
        if self.current_bundle is not None:
            try:
                self.current_easyeda_sym, self.current_parsed_sym = build_preview_symbol(
                    self.current_bundle,
                    altium_native_style=bool(self.altium_style_var.get()),
                    extra_sym_width_mils=self._sym_extra_width_mils,
                    extra_sym_height_mils=self._sym_extra_height_mils,
                )
                if self._symbol_source == "easyeda":
                    self._render_symbol_preview_card()
            except Exception:
                pass

    def _on_toggle_auto_celestial(self) -> None:
        self.cfg["auto_celestial"] = bool(self.auto_celestial_var.get())
        _save_config(self.cfg)
        if self.current_bundle is not None:
            self._auto_select_symbol_for_current_part()

    # ------------------------------------------------------------------
    # Schematic Symbol Source Selection & Live Preview (EasyEDA vs Celestial)
    # ------------------------------------------------------------------
    def _refresh_symbol_buttons(self) -> None:
        is_cel = self._symbol_source == "celestial"
        self.btn_sym_easyeda.configure(
            fg_color=BG_BTN if is_cel else ALTIUM_BLUE,
            hover_color=BG_BTN_HOVER if is_cel else ALTIUM_BLUE_HOVER,
            text_color=TEXT_SECONDARY if is_cel else "#FFFFFF",
        )
        self.btn_sym_celestial.configure(
            fg_color=ALTIUM_BLUE if is_cel else BG_BTN,
            hover_color=ALTIUM_BLUE_HOVER if is_cel else BG_BTN_HOVER,
            text_color="#FFFFFF" if is_cel else TEXT_SECONDARY,
        )

    def _set_symbol_source(self, source: str) -> None:
        if self._sym_box_3d_mode:
            self._exit_sym_box_3d_mode()
        self._symbol_source = source
        self._sym_fetch_seq += 1  # Invalidate any in-flight Celestial fetch from an earlier state
        self._refresh_symbol_buttons()
        self._sync_preview_card_mode()
        if source == "celestial":
            tpl = (
                self._selected_celestial_tpl
                or TEMPLATES_BY_LABEL.get(self.celestial_tpl_var.get())
                or CELESTIAL_TEMPLATES[0]
            )
            self._activate_celestial_template(tpl)
        else:
            if self.current_bundle is None or self.current_easyeda_sym is None:
                self._set_sym_preview_image(None, text="Symbol Preview", text_color="#808078")
                self.lbl_pin_safety.configure(text="EasyEDA symbol", text_color=TEXT_MUTED)
            else:
                self._render_symbol_preview_card()

    def _on_celestial_template_selected(self, label: str) -> None:
        tpl = TEMPLATES_BY_LABEL.get(label)
        if tpl is None:
            return
        if self._sym_box_3d_mode:
            self._exit_sym_box_3d_mode()
        self._symbol_source = "celestial"
        self._refresh_symbol_buttons()
        self._activate_celestial_template(tpl)

    def _auto_select_symbol_for_current_part(self) -> None:
        if self.current_bundle is None or self.current_parsed_sym is None:
            return
        tpl, mapping = suggest_celestial_template(
            self.current_bundle.meta,
            self.current_parsed_sym,
            self.current_parsed_fp,
        )
        if tpl is not None and mapping is not None and self.auto_celestial_var.get():
            self.celestial_tpl_var.set(tpl.label)
            self._symbol_source = "celestial"
            self._refresh_symbol_buttons()
            self._activate_celestial_template(tpl, precomputed_map=mapping)
        else:
            if tpl is not None:
                self.celestial_tpl_var.set(tpl.label)
                self._selected_celestial_tpl = tpl
                self._current_pin_map = mapping
            else:
                self._selected_celestial_tpl = TEMPLATES_BY_LABEL.get(self.celestial_tpl_var.get())
                self._current_pin_map = (
                    resolve_pin_mapping(
                        self._selected_celestial_tpl,
                        self.current_parsed_sym,
                        self.current_parsed_fp,
                    )
                    if self._selected_celestial_tpl is not None
                    else None
                )
            self._symbol_source = "easyeda"
            self._refresh_symbol_buttons()
            self._render_symbol_preview_card()

    def _activate_celestial_template(
        self,
        tpl: CelestialTemplate,
        precomputed_map: PinMappingResult | None = None,
    ) -> None:
        self._selected_celestial_tpl = tpl
        if self.current_parsed_sym is not None:
            self._current_pin_map = precomputed_map or resolve_pin_mapping(
                tpl, self.current_parsed_sym, self.current_parsed_fp
            )
        else:
            self._current_pin_map = None

        self._update_pin_safety_badge()

        # Fast path: if already cached locally on disk, load instantly (<3 ms) with zero flicker
        self._sym_fetch_seq += 1
        seq = self._sym_fetch_seq
        cache_file = get_celestial_cache_path(tpl)
        if cache_file.exists() and cache_file.stat().st_size > 256:
            try:
                sym = load_celestial_symbol(tpl)
                self._on_celestial_symbol_loaded(seq, tpl, sym)
                return
            except Exception:
                pass

        # Otherwise fetch from official Celestial GitHub off the UI thread
        self._set_sym_preview_image(None, text=f"Loading {tpl.label}...", text_color="#808078")

        def worker() -> None:
            try:
                sym = load_celestial_symbol(tpl)
                self._safe_after(0, lambda s=sym: self._on_celestial_symbol_loaded(seq, tpl, s))
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(0, lambda m=err_msg: self._on_celestial_symbol_error(seq, m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_celestial_symbol_loaded(self, seq: int, tpl: CelestialTemplate, sym) -> None:
        if seq != self._sym_fetch_seq:
            return
        self.current_celestial_sym = sym
        if self.current_parsed_sym is not None:
            self._current_pin_map = resolve_pin_mapping(
                tpl, self.current_parsed_sym, self.current_parsed_fp, cel_sym=sym
            )
        if self._symbol_source == "celestial":
            self._render_symbol_preview_card()

    def _on_celestial_symbol_error(self, seq: int, msg: str) -> None:
        if seq != self._sym_fetch_seq:
            return
        self.current_celestial_sym = None
        self._set_sym_preview_image(None, text="Load failed", text_color=STATUS_ERR)
        self.lbl_pin_safety.configure(text=f"Fetch error: {msg[:38]}", text_color=STATUS_ERR)

    def _is_user_contributed_preview_mode(self) -> bool:
        return self.search_source_var.get() == "User Contributed"

    def _on_preview_card_click(self, _event=None) -> None:
        if not self._is_user_contributed_preview_mode():
            self._open_symbol_compare_dialog()

    def _update_sym_dim_labels(self) -> None:
        for dim, val, btn in (
            ("w", self._sym_extra_width_mils, self.btn_sym_w_val),
            ("h", self._sym_extra_height_mils, self.btn_sym_h_val),
        ):
            steps = int(round(val / 200.0))
            if steps == 0:
                btn.configure(text="Auto", text_color=TEXT_SECONDARY, fg_color=BG_INPUT)
            else:
                sign = "+" if steps > 0 else ""
                btn.configure(text=f"{sign}{steps}", text_color="#FFFFFF", fg_color=ALTIUM_BLUE)

    def _rebuild_easyeda_spacing_preview(self) -> None:
        if self.current_bundle is None:
            return
        try:
            self.current_easyeda_sym, self.current_parsed_sym = build_preview_symbol(
                self.current_bundle,
                altium_native_style=bool(self.altium_style_var.get()),
                extra_sym_width_mils=self._sym_extra_width_mils,
                extra_sym_height_mils=self._sym_extra_height_mils,
            )
            if self._symbol_source == "easyeda":
                self._render_symbol_preview_card()
        except Exception:
            pass

    def _nudge_sym_dim(self, dim: str, delta_mils: float) -> None:
        if self.current_bundle is None:
            return
        if dim == "w":
            nxt = max(-400.0, min(1200.0, self._sym_extra_width_mils + float(delta_mils)))
            if nxt == self._sym_extra_width_mils:
                return
            self._sym_extra_width_mils = nxt
        else:
            nxt = max(-400.0, min(1200.0, self._sym_extra_height_mils + float(delta_mils)))
            if nxt == self._sym_extra_height_mils:
                return
            self._sym_extra_height_mils = nxt
        self._update_sym_dim_labels()
        self._rebuild_easyeda_spacing_preview()

    def _reset_sym_dim(self, dim: str) -> None:
        if dim == "w":
            if self._sym_extra_width_mils == 0.0:
                return
            self._sym_extra_width_mils = 0.0
        else:
            if self._sym_extra_height_mils == 0.0:
                return
            self._sym_extra_height_mils = 0.0
        self._update_sym_dim_labels()
        self._rebuild_easyeda_spacing_preview()

    def _sync_preview_card_mode(self) -> None:
        if self._is_user_contributed_preview_mode():
            self.sym_hdr.grid_remove()
            self.sym_tpl_row.grid_remove()
            self.easyeda_spacing_row.grid_remove()
            self.uc_fp_hdr.grid(row=0, column=0, padx=5, pady=(5, 4), sticky="ew")
            self.sym_preview_box.configure(fg_color="#000000")
            self.sym_preview_label.configure(cursor="")
        else:
            self.uc_fp_hdr.grid_remove()
            self.sym_hdr.grid(row=0, column=0, padx=5, pady=(5, 4), sticky="ew")
            if self._symbol_source == "celestial":
                self.easyeda_spacing_row.grid_remove()
                self.sym_tpl_row.grid(row=2, column=0, padx=5, pady=(0, 5), sticky="ew")
            else:
                self.sym_tpl_row.grid_remove()
                self.easyeda_spacing_row.grid(row=2, column=0, padx=5, pady=(0, 5), sticky="ew")
            self.sym_preview_box.configure(fg_color="#FAF9F0")
            self.sym_preview_label.configure(cursor="hand2")

    def _update_pin_safety_badge(self) -> None:
        if self._is_user_contributed_preview_mode():
            fp = self.current_parsed_fp
            if fp is None:
                self.lbl_pin_safety.configure(text="Footprint preview", text_color=TEXT_MUTED)
                return
            n_pads = len(getattr(fp, "pads", ()) or ())
            has_geom = bool(n_pads or getattr(fp, "tracks", ()) or getattr(fp, "arcs", ()))
            if not has_geom:
                self.lbl_pin_safety.configure(
                    text="No PCB Footprint (Symbol Only)", text_color=STATUS_WARN
                )
            else:
                fp_lbl = fp.name if len(fp.name) <= 26 else (fp.name[:24] + "…")
                self.lbl_pin_safety.configure(
                    text=f"{fp_lbl}  •  {n_pads} Pads", text_color=TEXT_SECONDARY
                )
            return

        if self._symbol_source == "easyeda":
            n_pins = len(self.current_parsed_sym.pins) if self.current_parsed_sym else 0
            style_lbl = "Native Style" if self.altium_style_var.get() else "Raw EasyEDA"
            self.lbl_pin_safety.configure(
                text=f"EasyEDA ({n_pins}P · {style_lbl})",
                text_color=TEXT_SECONDARY,
            )
            return

        pm = self._current_pin_map
        if pm is None:
            self.lbl_pin_safety.configure(text="Celestial symbol", text_color=TEXT_MUTED)
            return
        col = STATUS_OK if pm.severity == "ok" else (STATUS_WARN if pm.severity == "warn" else STATUS_ERR)
        self.lbl_pin_safety.configure(text=pm.summary, text_color=col)

    def _set_sym_preview_image(
        self,
        pil_img: Image.Image | None,
        *,
        text: str = "",
        text_color: str = "#808078",
    ) -> None:
        """Safely swap or clear the CTkImage on sym_preview_label without pyimage GC errors."""
        if pil_img is None:
            try:
                self.sym_preview_label._label.configure(image="")
            except Exception:
                pass
            self.sym_preview_label.configure(image=None, text=text, text_color=text_color)
            self._sym_preview_ctk = None
            return
        # Keep old self._sym_preview_ctk alive until Tk has switched to new_img!
        new_img = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=pil_img.size)
        self.sym_preview_label.configure(image=new_img, text="")
        self._sym_preview_ctk = new_img
        if hasattr(self, "btn_preview_3d"):
            self.btn_preview_3d.lift()

    def _render_symbol_preview_card(self) -> None:
        self._sync_preview_card_mode()
        self._update_pin_safety_badge()
        if self._sym_box_3d_mode:
            self._render_sym_box_3d(hq=True)
            return
        pw = max(176, int(self._sym_card_width) - 16)
        if self._is_user_contributed_preview_mode():
            ph = max(150, min(295, int(self._comp_panel_height) - 78))
            try:
                fp = self.current_parsed_fp
                if fp is None:
                    self._set_sym_preview_image(None, text="Footprint Preview", text_color="#8C8C92")
                    return
                has_geom = bool(
                    getattr(fp, "pads", ()) or getattr(fp, "tracks", ()) or getattr(fp, "arcs", ())
                )
                if not has_geom:
                    self._set_sym_preview_image(
                        None, text="No PCB Footprint\n(Symbol Only)", text_color=STATUS_WARN
                    )
                    return
                asset = preview_asset_from_parsed_footprint(fp, label=fp.name)
                img = render_2d_footprint_preview(asset, pw, ph)
                self._set_sym_preview_image(img)
            except Exception as exc:
                self._set_sym_preview_image(
                    None, text=f"Footprint error:\n{str(exc)[:42]}", text_color=STATUS_WARN
                )
            return

        ph = max(122, min(278, int(self._comp_panel_height) - 106))
        try:
            if self._symbol_source == "celestial":
                sym = self.current_celestial_sym
                tpl = self._selected_celestial_tpl
                if sym is None or tpl is None:
                    self._set_sym_preview_image(None, text="Select symbol", text_color="#808078")
                    return
                pm = self._current_pin_map.pin_map if (self._current_pin_map and self._current_pin_map.ok) else None
                badge_col = (
                    (0, 122, 204)
                    if (self._current_pin_map and self._current_pin_map.severity == "ok")
                    else ((185, 120, 20) if (self._current_pin_map and self._current_pin_map.severity == "warn") else (190, 55, 55))
                )
                short_lbl = tpl.label if len(tpl.label) <= 22 else (tpl.label[:20] + "…")
                img = render_symbol_preview(
                    sym,
                    pw,
                    ph,
                    pin_map=pm,
                    badge_text=f"Celestial: {short_lbl}",
                    badge_color=badge_col,
                )
            else:
                sym = self.current_easyeda_sym
                if sym is None:
                    self._set_sym_preview_image(None, text="No Symbol", text_color="#808078")
                    return
                img = render_symbol_preview(
                    sym,
                    pw,
                    ph,
                    badge_text="EasyEDA",
                    badge_color=(72, 72, 78),
                )

            self._set_sym_preview_image(img)
        except Exception as exc:
            self._set_sym_preview_image(
                None, text=f"Preview error:\n{str(exc)[:42]}", text_color=STATUS_WARN
            )

    def _open_symbol_compare_dialog(self) -> None:
        """Open Full Celestial Library Browser (7,800+ symbols) & Side-by-Side Symbol Compare."""
        dlg = ctk.CTkToplevel(self)
        title_part = self.current_bundle.meta.title if self.current_bundle else "Celestial Altium Library"
        dlg.title(f"Celestial Library Browser & Compare — {title_part}")
        dlg.geometry("1020x540")
        dlg.minsize(820, 440)
        dlg.configure(fg_color=BG_WINDOW)
        dlg.transient(self)
        dlg.grab_set()
        dlg.grid_columnconfigure(0, weight=1)
        dlg.grid_rowconfigure(0, weight=1)

        paned = tk.PanedWindow(
            dlg,
            orient="horizontal",
            bg=BG_WINDOW,
            sashwidth=5,
            sashrelief="flat",
            sashpad=0,
            bd=0,
            sashcursor="sb_h_double_arrow",
            opaqueresize=False,
        )
        paned.grid(row=0, column=0, padx=8, pady=8, sticky="nsew")

        # --- LEFT PANE: Full Celestial Catalog Browser (7,869 symbols) ---
        browser_card = ctk.CTkFrame(
            paned, fg_color=BG_PANEL, corner_radius=2, border_width=1, border_color=BORDER_PANEL
        )
        browser_card.grid_columnconfigure(0, weight=1)
        browser_card.grid_rowconfigure(3, weight=1)

        bhdr = ctk.CTkFrame(browser_card, fg_color=BG_HEADER, corner_radius=0, height=24)
        bhdr.grid(row=0, column=0, sticky="ew", padx=1, pady=(1, 0))
        bhdr.grid_columnconfigure(0, weight=1)
        lbl_browser_hdr = ctk.CTkLabel(
            bhdr,
            text="CELESTIAL CATALOG (Loading...)",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
            padx=8,
        )
        lbl_browser_hdr.grid(row=0, column=0, sticky="w")

        cat_var = ctk.StringVar(value="All")
        cat_menu = ctk.CTkOptionMenu(
            browser_card,
            variable=cat_var,
            values=["All"],
            height=24,
            corner_radius=2,
            fg_color=BG_INPUT,
            button_color=BG_BTN,
            button_hover_color=BG_BTN_HOVER,
            dropdown_fg_color=BG_PANEL,
            dropdown_hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
        )
        cat_menu.grid(row=1, column=0, padx=6, pady=(6, 4), sticky="ew")

        filter_row = ctk.CTkFrame(browser_card, fg_color="transparent")
        filter_row.grid(row=2, column=0, padx=6, pady=(0, 4), sticky="ew")
        filter_row.grid_columnconfigure(0, weight=1)

        filter_var = ctk.StringVar()
        filter_entry = ctk.CTkEntry(
            filter_row,
            textvariable=filter_var,
            placeholder_text="Filter (resistor, mosfet, bjt, stm32...)",
            height=25,
            corner_radius=2,
            border_width=1,
            fg_color=BG_INPUT,
            border_color=BORDER_INPUT,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=11),
        )
        filter_entry.grid(row=0, column=0, padx=(0, 4), sticky="ew")

        btn_refresh_idx = ctk.CTkButton(
            filter_row,
            text="↻",
            width=26,
            height=25,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=12, weight="bold"),
        )
        btn_refresh_idx.grid(row=0, column=1)

        list_scroll = ctk.CTkScrollableFrame(browser_card, fg_color=BG_INPUT, corner_radius=0)
        list_scroll.grid(row=3, column=0, padx=6, pady=(0, 4), sticky="nsew")
        list_scroll.grid_columnconfigure(0, weight=1)

        lbl_list_count = ctk.CTkLabel(
            browser_card,
            text="",
            font=ctk.CTkFont(family=FONT_UI, size=9),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        lbl_list_count.grid(row=4, column=0, padx=8, pady=(0, 5), sticky="ew")

        # --- RIGHT PANE: Side-by-Side EasyEDA vs Celestial Compare ---
        compare_wrap = ctk.CTkFrame(paned, fg_color=BG_WINDOW, corner_radius=0)
        compare_wrap.grid_columnconfigure(0, weight=1)
        compare_wrap.grid_columnconfigure(1, weight=1)
        compare_wrap.grid_rowconfigure(0, weight=1)

        paned.add(browser_card, minsize=230, width=285, stretch="never")
        paned.add(compare_wrap, minsize=520, stretch="always")

        left_card = ctk.CTkFrame(
            compare_wrap, fg_color=BG_PANEL, corner_radius=2, border_width=1, border_color=BORDER_PANEL
        )
        left_card.grid(row=0, column=0, padx=(0, 4), sticky="nsew")
        left_card.grid_columnconfigure(0, weight=1)
        left_card.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            left_card,
            text="EASYEDA SYMBOL",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
            fg_color=BG_HEADER,
            anchor="w",
            padx=10,
            height=24,
        ).grid(row=0, column=0, sticky="ew", padx=1, pady=(1, 0))

        if self.current_easyeda_sym is not None:
            easy_img = render_symbol_preview(
                self.current_easyeda_sym,
                320,
                280,
                badge_text="EasyEDA (Native Style)" if self.altium_style_var.get() else "EasyEDA (Raw)",
                badge_color=(72, 72, 78),
            )
            easy_ctk = ctk.CTkImage(light_image=easy_img, dark_image=easy_img, size=easy_img.size)
            easy_lbl = ctk.CTkLabel(left_card, image=easy_ctk, text="")
            dlg._easy_ctk = easy_ctk
        else:
            easy_lbl = ctk.CTkLabel(left_card, text="No LCSC part loaded yet", text_color=TEXT_MUTED)
        easy_lbl.grid(row=1, column=0, padx=8, pady=8)

        n_pins = len(self.current_parsed_sym.pins) if self.current_parsed_sym else 0
        ctk.CTkLabel(
            left_card,
            text=f"Original LCSC pinout ({n_pins} pins)" if self.current_parsed_sym else "Load a part to compare",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, padx=10, pady=(0, 6))

        def pick_easyeda() -> None:
            self._set_symbol_source("easyeda")
            dlg.destroy()

        ctk.CTkButton(
            left_card,
            text="Use EasyEDA Symbol",
            height=30,
            corner_radius=2,
            fg_color=ALTIUM_BLUE if self._symbol_source == "easyeda" else BG_BTN,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=11, weight="bold"),
            state="normal" if self.current_easyeda_sym is not None else "disabled",
            command=pick_easyeda,
        ).grid(row=3, column=0, padx=10, pady=(0, 10), sticky="ew")

        right_card = ctk.CTkFrame(
            compare_wrap, fg_color=BG_PANEL, corner_radius=2, border_width=1, border_color=BORDER_PANEL
        )
        right_card.grid(row=0, column=1, padx=(4, 0), sticky="nsew")
        right_card.grid_columnconfigure(0, weight=1)
        right_card.grid_rowconfigure(1, weight=1)

        rhdr = ctk.CTkFrame(right_card, fg_color=BG_HEADER, corner_radius=0, height=24)
        rhdr.grid(row=0, column=0, sticky="ew", padx=1, pady=(1, 0))
        rhdr.grid_columnconfigure(0, weight=1)
        cel_hdr_lbl = ctk.CTkLabel(
            rhdr,
            text="CELESTIAL ALTIUM LIBRARY",
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
            padx=10,
        )
        cel_hdr_lbl.grid(row=0, column=0, sticky="ew")

        cel_lbl = ctk.CTkLabel(right_card, text="Select a symbol from the left browser...", text_color=TEXT_MUTED)
        cel_lbl.grid(row=1, column=0, padx=8, pady=8)

        cel_status_lbl = ctk.CTkLabel(
            right_card,
            text="",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            text_color=TEXT_SECONDARY,
            wraplength=310,
        )
        cel_status_lbl.grid(row=2, column=0, padx=10, pady=(0, 6))

        btn_use_cel = ctk.CTkButton(
            right_card,
            text="Use Celestial Symbol",
            height=30,
            corner_radius=2,
            fg_color=ALTIUM_BLUE,
            hover_color=ALTIUM_BLUE_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family=FONT_UI, size=11, weight="bold"),
        )
        btn_use_cel.grid(row=3, column=0, padx=10, pady=(0, 10), sticky="ew")

        dlg_state: dict = {"tpl": None, "pm": None, "sym": None, "seq": 0, "entries": []}

        def preview_template(tpl: CelestialTemplate) -> None:
            dlg_state["seq"] += 1
            my_seq = dlg_state["seq"]
            dlg_state["tpl"] = tpl
            cel_hdr_lbl.configure(text=f"CELESTIAL — {tpl.category.upper()}")

            def apply_loaded(sym_obj) -> None:
                if not dlg.winfo_exists() or my_seq != dlg_state["seq"]:
                    return
                pm = (
                    resolve_pin_mapping(tpl, self.current_parsed_sym, self.current_parsed_fp, cel_sym=sym_obj)
                    if self.current_parsed_sym is not None
                    else None
                )
                dlg_state["pm"] = pm
                dlg_state["sym"] = sym_obj
                part_cnt = int(getattr(sym_obj, "part_count", 1) or 1)
                part_note = f" ({part_cnt} parts)" if part_cnt > 1 else ""
                if pm is not None:
                    col = STATUS_OK if pm.severity == "ok" else (STATUS_WARN if pm.severity == "warn" else STATUS_ERR)
                    cel_status_lbl.configure(text=f"{pm.summary}{part_note}", text_color=col)
                    btn_use_cel.configure(
                        state="normal" if pm.ok else "disabled",
                        fg_color=ALTIUM_BLUE if pm.ok else BG_BTN_DISABLED,
                        text_color="#FFFFFF" if pm.ok else TEXT_MUTED,
                    )
                else:
                    cel_status_lbl.configure(
                        text=f"{len(sym_obj.pins)} pins{part_note}", text_color=TEXT_SECONDARY
                    )
                    btn_use_cel.configure(state="disabled", fg_color=BG_BTN_DISABLED, text_color=TEXT_MUTED)

                short_lbl = tpl.label if len(tpl.label) <= 28 else (tpl.label[:26] + "…")
                im = render_symbol_preview(
                    sym_obj,
                    320,
                    280,
                    pin_map=(pm.pin_map if (pm and pm.ok) else None),
                    badge_text=f"Celestial: {short_lbl}",
                    badge_color=(0, 122, 204) if (pm is None or pm.ok) else (190, 55, 55),
                )
                cimg = ctk.CTkImage(light_image=im, dark_image=im, size=im.size)
                dlg._cel_ctk = cimg
                cel_lbl.configure(image=cimg, text="")

            cpath = get_celestial_cache_path(tpl)
            if cpath.exists() and cpath.stat().st_size > 256:
                try:
                    apply_loaded(load_celestial_symbol(tpl))
                    return
                except Exception:
                    pass

            cel_lbl.configure(image=None, text=f"Loading {tpl.label}...")
            cel_status_lbl.configure(text="Fetching from Celestial GitHub...", text_color=ALTIUM_BLUE_HOVER)

            def w() -> None:
                try:
                    s = load_celestial_symbol(tpl)
                    self._safe_after(0, lambda sym_obj=s: apply_loaded(sym_obj))
                except Exception as exc:
                    err_msg = str(exc)
                    self._safe_after(
                        0,
                        lambda m=err_msg: (
                            cel_lbl.configure(image=None, text=f"Load error:\n{m[:80]}"),
                            cel_status_lbl.configure(text=m[:80], text_color=STATUS_ERR),
                        )
                        if dlg.winfo_exists() and my_seq == dlg_state["seq"]
                        else None,
                    )

            threading.Thread(target=w, daemon=True).start()

        def pick_celestial() -> None:
            tpl = dlg_state["tpl"]
            if tpl is not None:
                self._selected_celestial_tpl = tpl
                self._current_pin_map = dlg_state["pm"]
                if dlg_state["sym"] is not None:
                    self.current_celestial_sym = dlg_state["sym"]
                if tpl.label in TEMPLATES_BY_LABEL:
                    self.celestial_tpl_var.set(tpl.label)
                else:
                    self.celestial_tpl_var.set(tpl.label[:28])
                self._symbol_source = "celestial"
                self._refresh_symbol_buttons()
                self._render_symbol_preview_card()
            dlg.destroy()

        btn_use_cel.configure(command=pick_celestial)

        filter_after_id = {"id": None}

        def render_browser_list() -> None:
            if not dlg.winfo_exists():
                return
            for ch in list_scroll.winfo_children():
                ch.destroy()
            entries = dlg_state["entries"]
            raw_cat = cat_var.get()
            cat_clean = raw_cat.split(" (", 1)[0] if " (" in raw_cat else raw_cat
            q = filter_var.get()
            matches = search_celestial_catalog(entries, query=q, category=cat_clean, limit=80)
            if not matches:
                ctk.CTkLabel(
                    list_scroll, text="No matching symbols", text_color=TEXT_MUTED, font=ctk.CTkFont(family=FONT_UI, size=10)
                ).pack(pady=16)
                lbl_list_count.configure(text="0 matches")
                return
            for idx, entry in enumerate(matches):
                bg = BG_PANEL if idx % 2 == 0 else BG_ROW_ALT
                txt = f" {entry.display_name}" if cat_clean != "All" else f" [{entry.category}] {entry.display_name}"
                btn = ctk.CTkButton(
                    list_scroll,
                    text=txt,
                    anchor="w",
                    height=22,
                    corner_radius=1,
                    fg_color=bg,
                    hover_color=ALTIUM_BLUE,
                    text_color=TEXT_PRIMARY,
                    font=ctk.CTkFont(family=FONT_UI, size=10),
                    command=lambda e=entry: preview_template(
                        make_dynamic_template(e.rel_path, category=e.category, label=e.display_name)
                    ),
                )
                btn.grid(row=idx, column=0, pady=1, sticky="ew")
            more = "+" if len(matches) >= 80 else ""
            lbl_list_count.configure(text=f"Showing {len(matches)}{more} of {len(entries):,} symbols")

        def schedule_filter(*_args) -> None:
            if filter_after_id["id"] is not None:
                try:
                    dlg.after_cancel(filter_after_id["id"])
                except Exception:
                    pass
            filter_after_id["id"] = dlg.after(120, render_browser_list)

        cat_menu.configure(command=lambda _v: render_browser_list())
        filter_var.trace_add("write", schedule_filter)

        def load_catalog_async(force: bool = False) -> None:
            lbl_browser_hdr.configure(text="CELESTIAL CATALOG (Syncing...)")

            def w() -> None:
                entries = load_celestial_catalog_index(force_refresh=force)
                self._catalog_entries = entries
                cats = get_catalog_categories(entries)
                cat_vals = [f"All ({len(entries):,})"] + [f"{c} ({n})" for c, n in cats]

                def done() -> None:
                    if not dlg.winfo_exists():
                        return
                    dlg_state["entries"] = entries
                    lbl_browser_hdr.configure(text=f"CELESTIAL CATALOG ({len(entries):,})")
                    cat_menu.configure(values=cat_vals)
                    cur_tpl = self._selected_celestial_tpl or TEMPLATES_BY_LABEL.get(self.celestial_tpl_var.get())
                    if cur_tpl is not None and not force:
                        matched_cat = next((cv for cv in cat_vals if cv.startswith(f"{cur_tpl.category} (")), cat_vals[0])
                        cat_var.set(matched_cat)
                    else:
                        cat_var.set(cat_vals[0])
                    render_browser_list()

                self._safe_after(0, done)

            threading.Thread(target=w, daemon=True).start()

        btn_refresh_idx.configure(command=lambda: load_catalog_async(force=True))

        load_catalog_async(force=False)
        init_tpl = self._selected_celestial_tpl or TEMPLATES_BY_LABEL.get(self.celestial_tpl_var.get()) or CELESTIAL_TEMPLATES[0]
        preview_template(init_tpl)

    # ------------------------------------------------------------------
    # Search & Fetch
    # ------------------------------------------------------------------
    def _close_search_source_popup(self) -> None:
        if getattr(self, "_source_popup_click_bind", None):
            try:
                self.unbind_all("<Button-1>")
            except Exception:
                pass
            self._source_popup_click_bind = None
        if self._source_popup is not None:
            try:
                self._source_popup.destroy()
            except Exception:
                pass
            self._source_popup = None

    def _on_source_popup_outside_click(self, event) -> None:
        popup = self._source_popup
        if popup is None or not popup.winfo_exists():
            self._close_search_source_popup()
            return
        w = event.widget
        # Ignore clicks inside the popup itself or on the source toggle button
        cur = w
        while cur is not None:
            if cur in (popup, self.search_source_btn, self.search_source_lbl, self.search_source_arrow):
                return
            cur = getattr(cur, "master", None)
        self._close_search_source_popup()

    def _toggle_search_source_popup(self) -> None:
        if self._source_popup is not None and self._source_popup.winfo_exists():
            self._close_search_source_popup()
            return

        self.update_idletasks()
        # Coordinates relative to root window `self`
        bx = self.search_source_btn.winfo_rootx() - self.winfo_rootx()
        by = (
            self.search_source_btn.winfo_rooty()
            - self.winfo_rooty()
            + self.search_source_btn.winfo_height()
            + 1
        )
        bw = max(160, self.search_source_btn.winfo_width())

        popup = tk.Frame(
            self,
            bg=BG_PANEL,
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER_PANEL,
            highlightcolor=BORDER_PANEL,
        )
        self._source_popup = popup

        cur_val = self.search_source_var.get()
        for opt in ("LCSC", "User Contributed"):
            is_cur = (opt == cur_val)
            row = tk.Label(
                popup,
                text=f"  {opt}",
                anchor="w",
                bg=BG_MENUBAR_ACTIVE if is_cur else BG_PANEL,
                fg="#FFFFFF" if is_cur else TEXT_PRIMARY,
                font=(FONT_UI, 10, "bold" if is_cur else "normal"),
                padx=8,
                pady=6,
                cursor="hand2",
            )
            row.pack(fill="x")

            def _on_enter(_e, r=row):
                r.configure(bg=ALTIUM_BLUE, fg="#FFFFFF")

            def _on_leave(_e, r=row, cur=is_cur):
                r.configure(
                    bg=BG_MENUBAR_ACTIVE if cur else BG_PANEL,
                    fg="#FFFFFF" if cur else TEXT_PRIMARY,
                )

            def _on_pick(_e, val=opt):
                self._close_search_source_popup()
                self.search_source_var.set(val)
                self._on_search_source_changed(val)
                return "break"

            row.bind("<Enter>", _on_enter)
            row.bind("<Leave>", _on_leave)
            row.bind("<Button-1>", _on_pick)

        popup.place(x=bx, y=by, width=bw)
        popup.lift()

        def _attach_dismiss() -> None:
            if self._source_popup is popup and popup.winfo_exists():
                self._source_popup_click_bind = self.bind_all(
                    "<Button-1>", self._on_source_popup_outside_click, add="+"
                )

        self.after(30, _attach_dismiss)

    def _on_search_source_changed(self, value: str) -> None:
        self._close_search_source_popup()
        self.search_source_lbl.configure(text=value)
        self._hide_hits()
        if value == "User Contributed":
            self.uc_fp_only_chk.grid(row=0, column=1, padx=(0, 6))
            self.search_entry.configure(
                placeholder_text="EasyEDA User Contributed keyword (e.g. ESP32, OLED, Relay) or UUID..."
            )
            self._set_status("Search source: EasyEDA User Contributed (community parts)", TEXT_SECONDARY)
        else:
            self.uc_fp_only_chk.grid_remove()
            self.search_entry.configure(
                placeholder_text="LCSC Part # (e.g. C465406), URL, or MPN..."
            )
            self._set_status("Search source: LCSC Official Catalog", TEXT_SECONDARY)
        self._render_symbol_preview_card()

    def _on_search_or_cancel(self) -> None:
        if self._is_fetching:
            self._cancel_active_fetch()
            return
        self._start_search()

    def _cancel_active_fetch(self, silent: bool = False) -> None:
        """Immediately abort any in-flight LCSC/EasyEDA HTTP request and unlock the UI."""
        self._fetch_seq += 1
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()
            self._active_cancel_event = None
        if self._active_http_session is not None:
            try:
                self._active_http_session.close()
            except Exception:
                pass
            self._active_http_session = None
        self._is_fetching = False
        self._set_busy(False)
        if self.current_bundle is not None:
            self.download_btn.configure(state="normal")
        if not silent:
            self._set_status("Fetch cancelled — ready", STATUS_WARN)

    def _refresh_current_fetch(self) -> None:
        """Cancel any hanging/active fetch and re-fetch the current part or search query."""
        if self._is_fetching:
            self._cancel_active_fetch(silent=True)
        elif self.is_busy:
            return
        if self.current_bundle is not None and self.current_bundle.meta.source == "user_contributed" and self.current_bundle.meta.easyeda_uuid:
            self._start_fetch_user_component(
                self.current_bundle.meta.easyeda_uuid,
                label=self.current_bundle.meta.title,
            )
            return
        query = self.search_var.get().strip()
        if not query and self.current_bundle is not None:
            query = self.current_bundle.meta.lcsc_id
            self.search_var.set(query)
        if not query:
            self._set_status("Enter an LCSC part # or keyword to refresh", STATUS_WARN)
            return
        self._start_search()

    def _paste_and_search(self) -> None:
        raw = self._read_clipboard_safe().strip()
        if not raw:
            self._set_status("Clipboard is empty", STATUS_WARN)
            return
        if self._is_fetching:
            self._cancel_active_fetch(silent=True)
        uid = extract_easyeda_uuid(raw)
        cid = extract_lcsc_id(raw)
        if uid and not cid:
            self.search_source_var.set("User Contributed")
            self._on_search_source_changed("User Contributed")
            self.search_var.set(uid)
            self._start_fetch_user_component(uid)
            return
        self.search_var.set(cid or raw)
        self._start_search()

    def _start_search(self) -> None:
        if self._is_fetching:
            self._cancel_active_fetch(silent=True)
        elif self.is_busy:
            return
        query = self.search_var.get().strip()
        if not query:
            self._set_status("Enter a part #, keyword, or EasyEDA UUID", STATUS_WARN)
            return

        uid = extract_easyeda_uuid(query)
        if uid:
            self._hide_hits()
            self.search_source_var.set("User Contributed")
            self._on_search_source_changed("User Contributed")
            self._start_fetch_user_component(uid)
            return

        if self.search_source_var.get() == "User Contributed":
            self._start_user_keyword_search(query)
            return

        cid = extract_lcsc_id(query)
        if cid:
            self._hide_hits()
            self._last_auto_lcsc = cid
            self.search_var.set(cid)
            self._start_fetch_lcsc(cid)
        else:
            self._start_keyword_search(query)

    def _start_keyword_search(self, keyword: str, *, page: int = 1, append: bool = False) -> None:
        self._fetch_seq += 1
        seq = self._fetch_seq
        self._is_fetching = True
        msg = (
            f"Loading page {page} of LCSC results for '{keyword}'..."
            if append
            else f"Searching LCSC for '{keyword}'..."
        )
        self._set_busy(True, msg, fetching=True)

        def worker() -> None:
            try:
                page_res = search_lcsc_keyword(keyword, limit=100, page=page)
                self.after(
                    0,
                    lambda s=seq, r=page_res: self._on_keyword_hits(s, keyword, r, append=append),
                )
            except Exception as exc:
                err_msg = f"Search failed: {exc}"
                self._safe_after(0, lambda s=seq, m=err_msg: self._on_fetch_error(s, m))

        threading.Thread(target=worker, daemon=True).start()

    def _start_user_keyword_search(
        self, keyword: str, *, page: int = 1, append: bool = False
    ) -> None:
        self._fetch_seq += 1
        seq = self._fetch_seq
        fp_only = bool(self.uc_fp_only_var.get())
        self._is_fetching = True
        msg = (
            f"Loading page {page} of User Contributed results for '{keyword}'..."
            if append
            else f"Searching EasyEDA User Contributed for '{keyword}'..."
        )
        self._set_busy(True, msg, fetching=True)

        def worker() -> None:
            try:
                page_res = search_user_contributed(
                    keyword, limit=100, page=page, only_with_footprint=fp_only
                )
                self.after(
                    0,
                    lambda s=seq, r=page_res: self._on_keyword_hits(s, keyword, r, append=append),
                )
            except Exception as exc:
                err_msg = f"User Contributed search failed: {exc}"
                self._safe_after(0, lambda s=seq, m=err_msg: self._on_fetch_error(s, m))

        threading.Thread(target=worker, daemon=True).start()

    def _load_more_search_results(self) -> None:
        if not self._search_last_keyword or self._search_cur_page >= self._search_total_pages:
            return
        if self._is_fetching:
            self._cancel_active_fetch(silent=True)
        next_page = self._search_cur_page + 1
        if self._search_last_source == "user_contributed":
            self._start_user_keyword_search(self._search_last_keyword, page=next_page, append=True)
        else:
            self._start_keyword_search(self._search_last_keyword, page=next_page, append=True)

    def _configure_hits_tree_columns(self, source: str) -> None:
        if source == "user_contributed":
            cols = [
                ("c1", "Title (PartNO)", 280, "w", True),
                ("c2", "Footprint", 240, "w", True),
                ("c3", "Type", 64, "center", False),
                ("c4", "Owner", 160, "w", True),
            ]
        else:
            cols = [
                ("c1", "LCSC Part #", 108, "w", False),
                ("c2", "Title", 300, "w", True),
                ("c3", "Footprint", 190, "w", True),
                ("c4", "Manufacturer", 160, "w", True),
            ]
        for cid, heading, width, anchor, stretch in cols:
            self.hits_tree.heading(cid, text=heading, anchor=anchor)
            self.hits_tree.column(cid, width=width, minwidth=54, anchor=anchor, stretch=stretch)

    def _on_keyword_hits(
        self,
        seq: int,
        keyword: str,
        page_res: SearchPageResult,
        *,
        append: bool = False,
    ) -> None:
        if seq != self._fetch_seq:
            return
        self._is_fetching = False
        self._set_busy(False)

        hits = page_res.hits
        self._search_last_keyword = keyword
        self._search_last_source = page_res.source
        self._search_cur_page = page_res.page
        self._search_total_pages = page_res.total_pages
        self._search_total_count = page_res.total_count

        if not append:
            self._suppress_tree_select = True
            try:
                for iid in self.hits_tree.get_children():
                    self.hits_tree.delete(iid)
            finally:
                self._suppress_tree_select = False
            self._search_hits_data.clear()
            self._search_hits_by_iid.clear()
            self._configure_hits_tree_columns(page_res.source)

        if not hits and not self._search_hits_data:
            self._hide_hits()
            self._set_status(f"No matches for '{keyword}'", STATUS_WARN)
            return

        existing_keys = {
            (h.uuid if h.source == "user_contributed" else h.lcsc_id)
            for h in self._search_hits_data
        }
        start_idx = len(self._search_hits_data)
        added = 0
        for hit in hits:
            dedup_key = hit.uuid if hit.source == "user_contributed" else hit.lcsc_id
            if dedup_key and dedup_key in existing_keys:
                continue
            existing_keys.add(dedup_key)
            idx = start_idx + added
            iid = f"r{idx}"
            tag = "even" if idx % 2 == 0 else "odd"
            if hit.source == "user_contributed":
                vals = (
                    hit.title,
                    hit.package or "—",
                    "FP" if hit.has_footprint else "Sym",
                    hit.contributor or "Community",
                )
            else:
                vals = (
                    hit.lcsc_id,
                    hit.title,
                    hit.package or "—",
                    hit.manufacturer or "—",
                )
            self.hits_tree.insert("", "end", iid=iid, values=vals, tags=(tag,))
            self._search_hits_data.append(hit)
            self._search_hits_by_iid[iid] = hit
            added += 1

        total_loaded = len(self._search_hits_data)
        src_lbl = "User Contributed" if page_res.source == "user_contributed" else "LCSC"
        total_txt = (
            "999+"
            if page_res.total_count >= 999 or page_res.total_pages >= 10
            else str(max(total_loaded, page_res.total_count))
        )
        self.hits_hdr_lbl.configure(
            text=(
                f"Search Results — {total_loaded} loaded (of {total_txt} {src_lbl}, "
                f"Page {page_res.page}/{page_res.total_pages})  •  Click or ↑/↓ to preview"
            )
        )
        if page_res.has_more:
            self.btn_hits_more.grid(row=0, column=1, padx=(4, 0), pady=3)
        else:
            self.btn_hits_more.grid_forget()

        self.hits_container.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="ew")
        self._set_status(
            f"Loaded {total_loaded} {src_lbl} parts for '{keyword}' — click any row to preview",
            TEXT_PRIMARY,
        )

    def _restore_hit_row_tag(self, iid: str | None) -> None:
        if not iid or not self.hits_tree.exists(iid):
            return
        try:
            idx = int(iid[1:]) if iid.startswith("r") else 0
        except ValueError:
            idx = 0
        self.hits_tree.item(iid, tags=("even" if idx % 2 == 0 else "odd",))

    def _on_hits_tree_motion(self, event) -> None:
        iid = self.hits_tree.identify_row(event.y)
        if iid == self._hits_hover_iid:
            return
        self._restore_hit_row_tag(self._hits_hover_iid)
        self._hits_hover_iid = iid or None
        if iid and self.hits_tree.exists(iid):
            self.hits_tree.item(iid, tags=("hover",))

    def _on_hits_tree_leave(self, _event=None) -> None:
        self._restore_hit_row_tag(self._hits_hover_iid)
        self._hits_hover_iid = None

    def _on_hits_tree_select(self, _event=None) -> None:
        if self._suppress_tree_select:
            return
        sel = self.hits_tree.selection()
        if not sel:
            return
        hit = self._search_hits_by_iid.get(sel[0])
        if hit is None:
            return
        # Debounce rapid ↑/↓ arrow navigation (140ms) so scanning 100+ rows stays silky smooth
        if self._tree_select_after_id is not None:
            try:
                self.after_cancel(self._tree_select_after_id)
            except Exception:
                pass
        self._tree_select_after_id = self.after(140, lambda h=hit: self._commit_hits_tree_select(h))

    def _commit_hits_tree_select(self, hit: SearchHit) -> None:
        self._tree_select_after_id = None
        if hit.source == "user_contributed":
            self._select_user_hit(hit)
        else:
            self._select_hit(hit.lcsc_id)

    def _select_hit(self, lcsc_id: str) -> None:
        if self._is_fetching:
            self._cancel_active_fetch(silent=True)
        self._last_auto_lcsc = lcsc_id
        self._start_fetch_lcsc(lcsc_id)

    def _select_user_hit(self, hit: SearchHit) -> None:
        if self._is_fetching:
            self._cancel_active_fetch(silent=True)
        self._start_fetch_user_component(hit.uuid, label=hit.title)

    def _hide_hits(self) -> None:
        self.hits_container.grid_forget()
        if hasattr(self, "_sync_search_scroll"):
            self.after_idle(self._sync_search_scroll)

    def _start_fetch_user_component(self, component_uuid: str, label: str = "") -> None:
        self._fetch_seq += 1
        seq = self._fetch_seq
        cancel_ev = threading.Event()
        http_sess = requests.Session()
        self._active_cancel_event = cancel_ev
        self._active_http_session = http_sess
        self._is_fetching = True
        disp = label or component_uuid[:10]
        self._set_busy(True, f"Fetching '{disp}' from EasyEDA User Contributed...", fetching=True)
        self.download_btn.configure(state="disabled")
        self.rot_z_var.set("0°")

        def worker() -> None:
            try:
                bundle = fetch_user_component(
                    component_uuid,
                    fetch_step=True,
                    fetch_thumb=True,
                    session=http_sess,
                    cancel_event=cancel_ev,
                )
                if cancel_ev.is_set():
                    return
                metrics = (
                    inspect_step_metrics(bundle.step_bytes, bundle.step_filename)
                    if bundle.step_bytes
                    else None
                )
                if cancel_ev.is_set():
                    return
                self._safe_after(0, lambda s=seq, b=bundle, m=metrics: self._on_component_loaded(b, m, seq=s))
            except FetchCancelledError:
                return
            except Exception as exc:
                if cancel_ev.is_set():
                    return
                err_msg = str(exc)
                self._safe_after(0, lambda s=seq, m=err_msg: self._on_fetch_error(s, m))
            finally:
                try:
                    http_sess.close()
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _start_fetch_lcsc(self, lcsc_id: str) -> None:
        self._fetch_seq += 1
        seq = self._fetch_seq
        cancel_ev = threading.Event()
        http_sess = requests.Session()
        self._active_cancel_event = cancel_ev
        self._active_http_session = http_sess
        self._is_fetching = True
        self._set_busy(True, f"Fetching {lcsc_id} from LCSC...", fetching=True)
        self.download_btn.configure(state="disabled")
        self.rot_z_var.set("0°")

        def worker() -> None:
            try:
                bundle = fetch_component(
                    lcsc_id,
                    fetch_step=True,
                    fetch_thumb=True,
                    session=http_sess,
                    cancel_event=cancel_ev,
                )
                if cancel_ev.is_set():
                    return
                metrics = (
                    inspect_step_metrics(bundle.step_bytes, bundle.step_filename)
                    if bundle.step_bytes
                    else None
                )
                if cancel_ev.is_set():
                    return
                self._safe_after(0, lambda s=seq, b=bundle, m=metrics: self._on_component_loaded(b, m, seq=s))
            except FetchCancelledError:
                return
            except Exception as exc:
                if cancel_ev.is_set():
                    return
                err_msg = str(exc)
                self._safe_after(0, lambda s=seq, m=err_msg: self._on_fetch_error(s, m))
            finally:
                try:
                    http_sess.close()
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_fetch_error(self, seq: int, msg: str) -> None:
        if seq != self._fetch_seq:
            return
        self._is_fetching = False
        self._active_cancel_event = None
        self._active_http_session = None
        self._on_error(msg)

    def _on_component_loaded(
        self, bundle: ComponentBundle, metrics: Model3DMetrics | None, *, seq: int | None = None
    ) -> None:
        if seq is not None and seq != self._fetch_seq:
            return
        self._is_fetching = False
        self._active_cancel_event = None
        self._active_http_session = None
        self._set_busy(False)
        self.current_bundle = bundle
        self.current_metrics = metrics
        meta = bundle.meta

        self.lbl_title.configure(text=meta.title or meta.mpn or meta.lcsc_id)
        self.lbl_lcsc_code.configure(text=meta.lcsc_id)

        self._prop_labels["mfr"].configure(text=meta.manufacturer or "—")
        pkg = meta.packaging or meta.package_name or "—"
        self._prop_labels["mpn"].configure(text=f"{meta.mpn or '—'}   •   {pkg}")

        supply_parts = []
        if meta.source == "user_contributed":
            supply_parts.append(f"User Contributed (by {meta.contributor or 'Community'})")
            if not meta.has_footprint:
                supply_parts.append("Symbol Only — No PCB Footprint")
        else:
            if meta.unit_price_usd is not None:
                supply_parts.append(f"${meta.unit_price_usd:.4f} USD")
            if meta.stock_qty is not None:
                supply_parts.append(f"{meta.stock_qty:,} in stock")
            if meta.jlcpcb_class:
                supply_parts.append(meta.jlcpcb_class)
        self._prop_labels["supply"].configure(
            text="   •   ".join(supply_parts) if supply_parts else "—"
        )

        self._prop_labels["desc"].configure(text=meta.description or "—")

        # Thumbnail
        if bundle.thumb_bytes:
            try:
                img = Image.open(io.BytesIO(bundle.thumb_bytes)).convert("RGBA")
                img.thumbnail((134, 134))
                self.current_thumb_ctk = ctk.CTkImage(
                    light_image=img, dark_image=img, size=img.size
                )
                self.thumb_label.configure(image=self.current_thumb_ctk, text="")
            except Exception:
                self.thumb_label.configure(image=None, text="No Preview")
        else:
            self.thumb_label.configure(image=None, text="No Preview")

        # Build live schematic symbol preview & run pin-safe Celestial auto-detect
        self._sym_fetch_seq += 1  # Cancel any stale background Celestial fetch from previous part
        self.current_celestial_sym = None
        self._sym_extra_width_mils = 0.0
        self._sym_extra_height_mils = 0.0
        self._update_sym_dim_labels()
        try:
            self.current_easyeda_sym, self.current_parsed_sym = build_preview_symbol(
                bundle,
                altium_native_style=bool(self.altium_style_var.get()),
                extra_sym_width_mils=0.0,
                extra_sym_height_mils=0.0,
            )
            self.current_parsed_fp = parse_easyeda_footprint(
                bundle.raw_result, fallback_name=f"{meta.lcsc_id}_FP"
            )
        except Exception as exc:
            self.current_easyeda_sym = None
            self.current_parsed_sym = None
            self.current_parsed_fp = None
            self._symbol_source = "easyeda"
            self._refresh_symbol_buttons()
            self.sym_preview_label.configure(image=None, text=f"Preview unavailable\n({str(exc)[:32]})")
            self.lbl_pin_safety.configure(text="EasyEDA preview unavailable", text_color=STATUS_WARN)
        else:
            if meta.source == "user_contributed":
                self._symbol_source = "easyeda"
                self._selected_celestial_tpl = None
                self._current_pin_map = None
                self._render_symbol_preview_card()
            else:
                self.btn_sym_compare.configure(state="normal")
                self._auto_select_symbol_for_current_part()

        # Clean 3D STEP status (without "(No PCB)")
        if bundle.step_bytes:
            if metrics:
                dim_txt = (
                    f"● STEP Ready  —  "
                    f"{metrics.width_mm:.2f} × {metrics.depth_mm:.2f} × {metrics.height_mm:.2f} mm  "
                    f"({metrics.file_size_kb:.0f} KB)"
                )
            else:
                dim_txt = f"● STEP Ready  —  {len(bundle.step_bytes) / 1024:.0f} KB"
            self._prop_labels["model3d"].configure(text=dim_txt, text_color=STATUS_OK)
        else:
            self._prop_labels["model3d"].configure(
                text="● 2D Only (No STEP model)", text_color=STATUS_WARN
            )

        self.btn_datasheet.configure(state="normal" if meta.datasheet_url else "disabled")
        self.btn_lcsc.configure(
            text="EasyEDA" if meta.source == "user_contributed" else "LCSC",
            state="normal" if meta.lcsc_url else "disabled",
        )
        self._sym_box_3d_mesh = None
        self._exit_sym_box_3d_mode()

        out_name = suggested_intlib_filename(meta.title or meta.mpn, meta.lcsc_id)
        self.download_btn.configure(state="normal", text=f"Download  {out_name}")
        self._set_status(f"Loaded {meta.title} ({meta.lcsc_id})", STATUS_OK)

    # ------------------------------------------------------------------
    # Export / Build .IntLib
    # ------------------------------------------------------------------
    def _start_download(self) -> None:
        if self.is_busy or self.current_bundle is None:
            return
        bundle = self.current_bundle
        out_dir = self.output_dir
        save_sources = bool(self.save_sources_var.get())
        save_datasheet_dir = self.datasheet_dir if self.save_datasheet_var.get() else None
        altium_style = bool(self.altium_style_var.get())
        extra_sym_w = float(self._sym_extra_width_mils)
        extra_sym_h = float(self._sym_extra_height_mils)
        rot_str = self.rot_z_var.get().replace("°", "").strip()
        extra_rot_z = float(rot_str or 0.0)

        cel_tpl: CelestialTemplate | None = None
        cel_map: PinMappingResult | None = None
        if self._symbol_source == "celestial" and bundle.meta.source != "user_contributed":
            cel_tpl = self._selected_celestial_tpl or TEMPLATES_BY_LABEL.get(self.celestial_tpl_var.get())
            if cel_tpl is not None and self.current_parsed_sym is not None:
                cel_map = self._current_pin_map or resolve_pin_mapping(
                    cel_tpl,
                    self.current_parsed_sym,
                    self.current_parsed_fp,
                    cel_sym=self.current_celestial_sym,
                )
            if cel_tpl is None or cel_map is None or not cel_map.ok:
                reason = cel_map.summary if cel_map else "Invalid Celestial symbol selection"
                self._set_status(f"Blocked: {reason} — switch to EasyEDA or a matching symbol", STATUS_ERR)
                return

        busy_msg = (
            f"Building {bundle.meta.title}.IntLib + Datasheet PDF..."
            if save_datasheet_dir is not None
            else f"Building {bundle.meta.title}.IntLib..."
        )
        self._set_busy(True, busy_msg)

        def worker() -> None:
            try:
                res = build_intlib(
                    bundle,
                    out_dir,
                    save_sources=save_sources,
                    altium_native_style=altium_style,
                    extra_rot_z_deg=extra_rot_z,
                    extra_sym_width_mils=extra_sym_w,
                    extra_sym_height_mils=extra_sym_h,
                    celestial_template=cel_tpl,
                    celestial_pin_map=cel_map,
                    datasheet_output_dir=save_datasheet_dir,
                )
                self._safe_after(0, lambda: self._on_build_done(res))
            except Exception as exc:
                err_msg = f"Build failed: {exc}"
                self._safe_after(0, lambda m=err_msg: self._on_error(m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_build_done(self, res: BuildResult) -> None:
        self._set_busy(False)
        self.download_btn.configure(state="normal")
        size_kb = res.intlib_path.stat().st_size / 1024.0
        ds_note = f" + {res.datasheet_path.name}" if res.datasheet_path else ""
        self._set_status(f"Saved {res.intlib_path.name} ({size_kb:.1f} KB){ds_note}", STATUS_OK)
        self._add_history_entry(res, size_kb)
        if self._preview_visible:
            self._open_3d_preview_for_intlib(res.intlib_path)

    def _add_history_entry(self, res: BuildResult, size_kb: float) -> None:
        if self.empty_hist_lbl.winfo_exists():
            self.empty_hist_lbl.destroy()

        bg = BG_PANEL if self._history_count % 2 == 0 else BG_ROW_ALT
        self._history_count += 1

        existing_rows = self.history_scroll.pack_slaves()
        row = ctk.CTkFrame(self.history_scroll, fg_color=bg, corner_radius=1, height=28)
        if existing_rows:
            row.pack(fill="x", padx=1, pady=1, before=existing_rows[0])
        else:
            row.pack(fill="x", padx=1, pady=1)
        row.grid_columnconfigure(1, weight=1)

        ts = datetime.now().strftime("%H:%M:%S")
        step_dot = "3D STEP" if res.has_3d_step else "2D"
        dot_color = STATUS_OK if res.has_3d_step else STATUS_WARN

        ctk.CTkLabel(
            row,
            text=ts,
            font=ctk.CTkFont(family=FONT_MONO, size=10),
            text_color=TEXT_MUTED,
            width=58,
            anchor="w",
        ).grid(row=0, column=0, padx=(8, 4), pady=4)

        sym_tag = f" • {res.symbol_source}" if res.symbol_source.startswith("Celestial") else ""
        pdf_tag = " • PDF" if res.datasheet_path else ""
        name_lbl = ctk.CTkLabel(
            row,
            text=f"{res.intlib_path.name}   ({res.pin_count}P / {res.pad_count}Pad, {size_kb:.0f} KB{sym_tag}{pdf_tag})",
            font=ctk.CTkFont(family=FONT_UI, size=11),
            text_color=TEXT_PRIMARY,
            anchor="w",
            cursor="hand2",
        )
        name_lbl.grid(row=0, column=1, padx=4, pady=4, sticky="ew")
        name_lbl.bind("<Button-1>", lambda _e, p=res.intlib_path: self._open_3d_preview_for_intlib(p))

        ctk.CTkLabel(
            row,
            text=step_dot,
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            text_color=dot_color,
        ).grid(row=0, column=2, padx=6, pady=4)

        ctk.CTkButton(
            row,
            text="Show",
            width=50,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=ALTIUM_BLUE,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family=FONT_UI, size=10, weight="bold"),
            command=lambda p=res.intlib_path: self._open_3d_preview_for_intlib(p),
        ).grid(row=0, column=3, padx=(2, 4), pady=3)

        ctk.CTkButton(
            row,
            text="File",
            width=42,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color=BG_BTN_HOVER,
            text_color=TEXT_SECONDARY,
            font=ctk.CTkFont(family=FONT_UI, size=10),
            command=lambda p=res.intlib_path: self._reveal_in_explorer(p),
        ).grid(row=0, column=4, padx=(0, 4), pady=3)

        ctk.CTkButton(
            row,
            text="Delete",
            width=50,
            height=22,
            corner_radius=2,
            border_width=1,
            border_color=BORDER_INPUT,
            fg_color=BG_BTN,
            hover_color="#A83232",
            text_color="#E58B8B",
            font=ctk.CTkFont(family=FONT_UI, size=10),
            command=lambda p=res.intlib_path, r=row: self._delete_recent_export(p, r),
        ).grid(row=0, column=5, padx=(0, 6), pady=3)

    def _delete_recent_export(self, intlib_path: Path, row_widget: ctk.CTkFrame) -> None:
        """Delete the exported .IntLib file directly from disk and remove its Recent Exports row."""
        try:
            if intlib_path.exists():
                intlib_path.unlink()
        except PermissionError:
            self._set_status(
                f"Cannot delete {intlib_path.name} — file is open/locked in Altium Designer",
                STATUS_ERR,
            )
            return
        except Exception as exc:
            self._set_status(f"Delete failed: {exc}", STATUS_ERR)
            return

        if self._preview_visible and self._preview_current_path == intlib_path:
            self._preview_current_path = None
            self._hide_preview_pane()

        if row_widget.winfo_exists():
            row_widget.destroy()

        if not self.history_scroll.pack_slaves():
            self.empty_hist_lbl = ctk.CTkLabel(
                self.history_scroll,
                text="No exports yet. Copy an LCSC part # (e.g. C465406) to begin.",
                font=ctk.CTkFont(family=FONT_UI, size=11),
                text_color=TEXT_MUTED,
            )
            self.empty_hist_lbl.pack(pady=18)

        self._set_status(f"Deleted {intlib_path.name}", STATUS_WARN)

    # ------------------------------------------------------------------
    # Shared Helpers
    # ------------------------------------------------------------------
    def _set_busy(self, busy: bool, status_msg: str | None = None, *, fetching: bool = False) -> None:
        self.is_busy = busy
        if busy and fetching:
            # While fetching, turn Search into a clickable Cancel button & keep Refresh active
            self.search_btn.configure(
                state="normal",
                text="Cancel",
                fg_color="#A83B3B",
                hover_color="#C74B4B",
            )
            self.paste_btn.configure(state="normal")
            self.refresh_btn.configure(state="normal")
        else:
            state = "disabled" if busy else "normal"
            self.search_btn.configure(
                state=state,
                text="Search",
                fg_color=ALTIUM_BLUE,
                hover_color=ALTIUM_BLUE_HOVER,
            )
            self.paste_btn.configure(state=state)
            self.refresh_btn.configure(state=state)
        if busy:
            self.download_btn.configure(state="disabled")
        if status_msg:
            self._set_status(status_msg, ALTIUM_BLUE_HOVER)

    def _set_status(self, msg: str, color: str = TEXT_SECONDARY) -> None:
        self.status_label.configure(text=msg, text_color=color)

    def _on_error(self, msg: str) -> None:
        self._set_busy(False)
        if self.current_bundle is not None:
            self.download_btn.configure(state="normal")
        self._set_status(f"Error: {msg}", STATUS_ERR)

    def _choose_output_dir(self) -> None:
        chosen = filedialog.askdirectory(
            initialdir=str(self.output_dir), title="Select Output Folder"
        )
        if chosen:
            self.output_dir = Path(chosen)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self.dir_var.set(str(self.output_dir))
            self.cfg["output_dir"] = str(self.output_dir)
            _save_config(self.cfg)

    def _open_output_dir(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self.output_dir))

    def _choose_datasheet_dir(self) -> None:
        initial = str(self.datasheet_dir if self.datasheet_dir.exists() else self.output_dir)
        chosen = filedialog.askdirectory(
            initialdir=initial, title="Select Datasheet (.PDF) Folder"
        )
        if chosen:
            self.datasheet_dir = Path(chosen)
            self.datasheet_dir.mkdir(parents=True, exist_ok=True)
            self.ds_dir_var.set(str(self.datasheet_dir))
            self.cfg["datasheet_dir"] = str(self.datasheet_dir)
            _save_config(self.cfg)

    def _open_datasheet_dir(self) -> None:
        self.datasheet_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self.datasheet_dir))

    @staticmethod
    def _reveal_in_explorer(file_path: Path) -> None:
        if file_path.exists():
            subprocess.Popen(["explorer", f"/select,{file_path}"])
        else:
            os.startfile(str(file_path.parent))

    def _open_datasheet(self) -> None:
        if self.current_bundle and self.current_bundle.meta.datasheet_url:
            webbrowser.open(self.current_bundle.meta.datasheet_url)

    def _open_lcsc(self) -> None:
        if self.current_bundle and self.current_bundle.meta.lcsc_url:
            webbrowser.open(self.current_bundle.meta.lcsc_url)


def main() -> None:
    app = LcscToIntLibApp()
    app.mainloop()


if __name__ == "__main__":
    main()
