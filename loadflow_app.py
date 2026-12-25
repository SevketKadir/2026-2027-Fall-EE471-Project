"""
EE471 Yük Akışı Aracı -- ARAYÜZ (MODULE 8) ve programın giriş noktası
====================================================================

    python loadflow_app.py                 -> arayüzü açar
    python loadflow_app.py vaka.json       -> arayüzsüz çalışır (komut satırı)
    python loadflow_app.py --test a.json   -> çekirdek testleri

Kural: arayüz HİÇ hesap yapmaz. Yalnızca self.case'i (ham tablolar)
düzenler ve loadflow_core.run_load_flow()'u çağırır. Yük akışı hesapları
loadflow_core.py, analizler (kritik noktalar, yük taraması, N-1, senaryo
kaydı) loadflow_analysis.py içindedir.

Sekmeler vakadaki bölümlerden OTOMATİK oluşur: her JSON bölümü (Node, Line,
Transformer...) için bir tablo. Final vakasında yeni bir bölüm ya da alan
gelirse arayüz kodu değişmeden onu da gösterir.
"""
from __future__ import annotations

import math
import re
import sys
from functools import partial
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any

import loadflow_analysis as analysis
import loadflow_core as core


def fmt(value: Any) -> str:
    """Tabloda gösterim için kısa metin."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


# =============================================================================
# Satır ekleme / düzenleme penceresi
# =============================================================================
class RowEditor(tk.Toplevel):
    """Bir satırın her alanı için bir giriş kutusu açan modal pencere.

    Alan tipine göre widget seçilir:
      bool              -> onay kutusu (Checkbutton)
      baraya referans   -> bara isimlerinden açılır liste
      sabit seçenekli   -> açılır liste (ör. bus_type: slack/pv/pq)
      diğerleri         -> metin kutusu (Entry)
    Tamam'a basılınca değerler doğru tipe çevrilir; hata varsa pencere
    kapanmaz ve mesaj gösterilir. Sonuç self.result'a yazılır.
    """

    def __init__(self, master: tk.Misc, case: core.Case, section: str,
                 row: dict[str, Any], title: str):
        super().__init__(master)
        self.title(title)
        self.transient(master.winfo_toplevel())
        self.resizable(False, False)
        self.case = case
        self.section = section
        self.original_name = row.get("name")
        self.result: dict[str, Any] | None = None
        self.vars: dict[str, tk.Variable] = {}
        self.types: dict[str, type] = {}

        form = ttk.Frame(self, padding=10)
        form.pack(fill="both", expand=True)
        nodes = case.node_names()
        for r, column in enumerate(case.columns[section]):
            typ = core.column_type(case, section, column)
            self.types[column] = typ
            value = row.get(column)
            ttk.Label(form, text=column).grid(row=r, column=0, sticky="e",
                                              padx=(0, 8), pady=2)
            var: tk.Variable
            if typ is bool:
                var = tk.BooleanVar(value=bool(value))
                ttk.Checkbutton(form, variable=var).grid(row=r, column=1, sticky="w")
            elif column in core.NODE_REF_FIELDS:
                var = tk.StringVar(value=str(value))
                ttk.Combobox(form, textvariable=var, values=nodes, width=24,
                             state="readonly").grid(row=r, column=1, sticky="w")
            elif (section, column) in core.CHOICES:
                var = tk.StringVar(value=str(value))
                ttk.Combobox(form, textvariable=var, width=24, state="readonly",
                             values=core.CHOICES[(section, column)]
                             ).grid(row=r, column=1, sticky="w")
            else:
                var = tk.StringVar(value=str(value))   # str(): tam hassasiyet
                ttk.Entry(form, textvariable=var, width=27).grid(row=r, column=1,
                                                                 sticky="w")
            self.vars[column] = var

        # Şönt / trafo: bara değişince anma gerilimi o baranın base_kv'sine çekilir
        # (kullanıcı isterse sonra elle değiştirebilir).
        for ref, kv_field in core.RATED_KV_FIELDS.get(section, {}).items():
            if ref in self.vars and kv_field in self.vars:
                self.vars[ref].trace_add("write", partial(self._follow_bus_kv, ref, kv_field))

        buttons = ttk.Frame(self, padding=(10, 0, 10, 10))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="OK", command=self._on_ok).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right", padx=6)
        self.bind("<Return>", lambda _e: self._on_ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()                 # pencere kapanana kadar ana pencere kilitli

    def _follow_bus_kv(self, ref: str, kv_field: str, *_trace: Any) -> None:
        kv = core.node_base_kv(self.case, str(self.vars[ref].get()))
        if kv is not None:
            self.vars[kv_field].set(str(kv))

    def _on_ok(self) -> None:
        out: dict[str, Any] = {}
        for column, var in self.vars.items():
            try:
                out[column] = core.convert_value(var.get(), self.types[column])
            except ValueError as e:
                messagebox.showerror("Invalid value", f"{column}: {e}", parent=self)
                return
        problem = self._check(out)
        if problem:
            messagebox.showerror("Invalid value", problem, parent=self)
            return
        self.result = out
        self.destroy()

    def _check(self, out: dict[str, Any]) -> str:
        """Tip dışındaki basit kurallar. Boş metin = sorun yok."""
        if "name" in out and not str(out["name"]).strip():
            return "name cannot be empty."
        if self.section == "Node":
            others = set(self.case.node_names()) - {self.original_name}
            if out["name"] in others:
                return f"A bus named '{out['name']}' already exists."
        return ""

    @classmethod
    def ask(cls, master: tk.Misc, case: core.Case, section: str,
            row: dict[str, Any], title: str) -> dict[str, Any] | None:
        """Pencereyi açar, kapanmasını bekler, sonucu (ya da None) döndürür."""
        dialog = cls(master, case, section, row, title)
        master.wait_window(dialog)
        return dialog.result


# =============================================================================
# Bir bölümü (ör. Line) gösteren tablo sekmesi
# =============================================================================
class TableFrame(ttk.Frame):
    """Üstte arama kutusu ve butonlar, altta ttk.Treeview tablosu.

    Treeview satırlarının iid'si, satırın case.tables[section] listesindeki
    indeksidir; böylece seçili satır doğrudan listeden bulunur (arama ile
    bazı satırlar gizlense bile).
    """

    def __init__(self, master: tk.Misc, app: LoadFlowApp, section: str):
        super().__init__(master)
        self.app = app
        self.section = section
        single = section in core.SINGLE_ROW_SECTIONS

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=4, pady=4)
        ttk.Label(bar, text="Search:").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_a: self.refresh())
        ttk.Entry(bar, textvariable=self.filter_var, width=22).pack(side="left", padx=4)
        if not single:
            ttk.Button(bar, text="Add", command=self.add).pack(side="left", padx=2)
        ttk.Button(bar, text="Edit", command=self.edit).pack(side="left", padx=2)
        if not single:
            ttk.Button(bar, text="Delete", command=self.delete).pack(side="left", padx=2)
            ttk.Button(bar, text="Toggle in service",
                       command=self.toggle_service).pack(side="left", padx=2)
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="right")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(body, show="headings", selectmode="browse")
        ysb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(body, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.tree.tag_configure("off", foreground="gray")   # devre dışı satırlar
        self.tree.bind("<Double-1>", lambda _e: self.edit())
        self.tree.bind("<Delete>", lambda _e: self.delete())

    # --- görüntüleme -------------------------------------------------------
    def refresh(self) -> None:
        case = self.app.case
        columns = case.columns[self.section]
        rows = case.tables[self.section]
        self.tree.configure(columns=columns)
        for c in columns:
            self.tree.heading(c, text=c)
            width = 140 if c == "name" or c in core.NODE_REF_FIELDS else max(70, 8 * len(c))
            self.tree.column(c, width=width, anchor="center", stretch=False)
        self.tree.delete(*self.tree.get_children())
        text = self.filter_var.get().strip().lower()
        shown = 0
        for i, row in enumerate(rows):
            values = [fmt(row.get(c)) for c in columns]
            if text and not any(text in v.lower() for v in values):
                continue
            tags = () if core.in_service(row) else ("off",)
            self.tree.insert("", "end", iid=str(i), values=values, tags=tags)
            shown += 1
        self.count_label.configure(
            text=f"{len(rows)} rows" + (f" ({shown} shown)" if text else ""))

    def _selected(self) -> int | None:
        selection = self.tree.selection()
        if selection:
            return int(selection[0])
        if self.section in core.SINGLE_ROW_SECTIONS:
            return 0
        messagebox.showinfo("No selection", "Select a row in the table first.", parent=self)
        return None

    def _select(self, index: int) -> None:
        iid = str(index)
        if self.tree.exists(iid):
            self.tree.selection_set(iid)
            self.tree.see(iid)

    # --- düzenleme ---------------------------------------------------------
    def add(self) -> None:
        case = self.app.case
        needs_node = any(c in core.NODE_REF_FIELDS for c in case.columns[self.section])
        if needs_node and not case.node_names():
            messagebox.showinfo("No buses", "Add a bus on the Node tab first.",
                                parent=self)
            return
        row = core.new_row(case, self.section)
        result = RowEditor.ask(self, case, self.section, row, f"Add {self.section}")
        if result is None:
            return
        case.tables[self.section].append(result)
        self.app.on_case_changed(self.section, f"{self.section} added: {result.get('name', '')}",
                                 all_tables=self.section == "Node")
        self._select(len(case.tables[self.section]) - 1)

    def edit(self) -> None:
        index = self._selected()
        if index is None:
            return
        case = self.app.case
        row = case.tables[self.section][index]
        result = RowEditor.ask(self, case, self.section, dict(row),
                               f"Edit {self.section}: {row.get('name', index)}")
        if result is None or result == row:
            return
        renamed = self.section == "Node" and result["name"] != row["name"]
        note = ""
        if renamed:
            n = core.rename_node(case, row["name"], result["name"])
            note = f" ({n} element references updated)"
        row.update(result)
        self.app.on_case_changed(self.section, f"{self.section} edited: {row.get('name', '')}{note}",
                                 all_tables=renamed or self.section == "Network")
        self._select(index)

    def delete(self) -> None:
        index = self._selected()
        if index is None or self.section in core.SINGLE_ROW_SECTIONS:
            return
        case = self.app.case
        row = case.tables[self.section][index]
        name = row.get("name", index)
        if self.section == "Node":
            attached = core.connected_elements(case, str(name))
            question = f"Delete bus '{name}'?"
            if attached:
                per_section = ", ".join(f"{s}: {n}" for s, n in
                                        sorted(_count_sections(attached).items()))
                question += (f"\n\nElements connected to this bus will also be deleted ({per_section}).")
            if not messagebox.askyesno("Delete bus", question, parent=self):
                return
            core.delete_node(case, index, cascade=True)
            self.app.on_case_changed(self.section, f"Bus deleted: {name}", all_tables=True)
        else:
            if not messagebox.askyesno("Delete", f"Delete {self.section} '{name}'?",
                                       parent=self):
                return
            del case.tables[self.section][index]
            self.app.on_case_changed(self.section, f"{self.section} deleted: {name}")

    def toggle_service(self) -> None:
        index = self._selected()
        if index is None:
            return
        row = self.app.case.tables[self.section][index]
        if "in_service" not in row:
            messagebox.showinfo("Not supported",
                                f"The {self.section} section has no in_service field.", parent=self)
            return
        row["in_service"] = not core.in_service(row)
        state = "in service" if row["in_service"] else "out of service"
        self.app.on_case_changed(self.section, f"{self.section} '{row.get('name', index)}' is now {state}")
        self._select(index)


def _count_sections(items: list[tuple[str, int]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for section, _i in items:
        counts[section] = counts.get(section, 0) + 1
    return counts


# =============================================================================
# Sonuç tablosu (yalnız gösterim: sıralama, arama, ihlal renklendirme)
# =============================================================================
# Sütunlara göre sayı biçimi; listede olmayan sayılar 3 ondalıkla gösterilir.
RESULT_FORMATS = {"vm_pu": "{:.5f}", "va_deg": "{:.4f}", "loading_pct": "{:.2f}",
                  "vmin": "{:.4f}", "max_loading": "{:.1f}", "factor": "{:.3f}",
                  "margin": "{:.4f}", "limit": "{:.6g}"}


def _natural_key(value: Any) -> tuple[Any, ...]:
    """Sıralama anahtarı: sayılar sayı olarak, metinler 'doğal' sırayla
    ('Bus 2' < 'Bus 10'), boş hücreler en sona."""
    if value is None or value == "":
        return (2,)
    if isinstance(value, (int, float)):
        return (0, float(value))
    parts = re.split(r"(\d+)", str(value))
    return (1, tuple(int(p) if p.isdigit() else p.lower() for p in parts))


class ResultTable(ttk.Frame):
    """Sonuç satırlarını (dict listesi) gösteren salt-okunur tablo.
    Başlığa tıklayınca o sütuna göre sıralar (tekrar tıklayınca ters).
    '_flag' = True olan satırlar (limit ihlali, aşırı yük) kırmızı, '_near' = True
    olanlar (limite yakın) turuncu gösterilir. widths: varsayılandan farklı sütun
    genişlikleri [piksel]; hint: sıralama ipucu yazılsın mı (dar tablolarda hayır)."""

    def __init__(self, master: tk.Misc, columns: list[tuple[str, str]],
                 widths: dict[str, int] | None = None, hint: bool = True):
        super().__init__(master)
        self.columns = columns
        self.rows: list[dict[str, Any]] = []
        self.sort_key: str | None = None
        self.sort_desc = False

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=4, pady=4)
        ttk.Label(bar, text="Search:").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_a: self.refresh())
        ttk.Entry(bar, textvariable=self.filter_var, width=22).pack(side="left", padx=4)
        self.only_flagged = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Show only violations", variable=self.only_flagged,
                        command=self.refresh).pack(side="left", padx=8)
        if hint:
            ttk.Label(bar, text="Click a column header to sort.",
                      foreground="gray").pack(side="left", padx=8)
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="right")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        keys = [k for k, _h in columns]
        self.tree = ttk.Treeview(body, columns=keys, show="headings", selectmode="browse")
        for key, header in columns:
            left = key in ("details", "event")          # uzun metinler sola yaslı
            self.tree.heading(key, text=header, command=partial(self.sort_by, key),
                              anchor="w" if left else "center")
            width = 110 if key in ("bus", "name", "from", "to", "status") else 95
            width = (widths or {}).get(key, width)
            self.tree.column(key, width=width, stretch=False,
                             anchor="w" if left else "center")
        ysb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(body, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.tree.tag_configure("flag", foreground="red")
        self.tree.tag_configure("near", foreground=ORANGE)

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.refresh()

    def sort_by(self, key: str) -> None:
        self.sort_desc = (not self.sort_desc) if self.sort_key == key else False
        self.sort_key = key
        self.refresh()

    @staticmethod
    def _cell(key: str, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, float):
            text = RESULT_FORMATS.get(key, "{:.3f}").format(value)
            if key == "margin" and abs(value) >= 1:     # MW / MVAr / MVA: 4 ondalık gereksiz
                text = f"{value:.2f}"
            # -1e-13 gibi değerler "-0.000" görünmesin
            return text.lstrip("-") if float(text) == 0 else text
        return str(value)

    def refresh(self) -> None:
        for key, header in self.columns:              # sıralama okunu güncelle
            arrow = (" ▼" if self.sort_desc else " ▲") if key == self.sort_key else ""
            self.tree.heading(key, text=header + arrow)
        self.tree.delete(*self.tree.get_children())
        text = self.filter_var.get().strip().lower()
        rows = self.rows
        if self.sort_key is not None:
            key = self.sort_key
            rows = sorted(rows, key=lambda r: _natural_key(r.get(key)), reverse=self.sort_desc)
        shown = 0
        for row in rows:
            cells = [self._cell(k, row.get(k)) for k, _h in self.columns]
            if self.only_flagged.get() and not row.get("_flag"):
                continue
            if text and not any(text in c.lower() for c in cells):
                continue
            tags = "flag" if row.get("_flag") else "near" if row.get("_near") else ""
            self.tree.insert("", "end", values=cells, tags=tags)
            shown += 1
        flagged = sum(1 for r in self.rows if r.get("_flag"))
        self.count_label.configure(text=f"{shown} of {len(self.rows)} rows, {flagged} violation(s)")


# =============================================================================
# Renkler ve görünüm
# =============================================================================
NAVY = "#1f3a5f"          # seçili sekme, başlıklar
LIGHT = "#dce6f2"         # seçili olmayan sekme
HOVER = "#b8cce4"         # fare üzerindeki sekme
GREEN = "#1e7b34"         # SOLVE butonu, "Converged"
RED = "#c0392b"           # NOT CONVERGED, hatalar
ORANGE = "#b35900"        # uyarılar, enerjisiz baralar

# Messages sekmesindeki satır türleri: etiket -> (renk, kalın mı, arka plan)
LOG_TAGS = {
    "header": (NAVY, True, None),           # === Opened / Solve / Validation
    "ok": (GREEN, True, None),              # Converged ...
    "bad": ("white", True, RED),            # NOT CONVERGED ...
    "error": (RED, True, None),             # [ERROR]
    "warning": (ORANGE, False, None),       # [warning]
    core.NOTE_DEENERGIZED: (ORANGE, True, "#fff1e0"),   # enerjisiz baralar, karşılanmayan yük
    core.NOTE_SLACK: ("#1f4e99", True, None),           # slack seçimi
    core.NOTE_QLIMIT: ("#6a1b9a", True, None),          # PV -> PQ dönüşümleri
    core.NOTE_WARNING: (ORANGE, True, None),            # "PV'ye dönebilir", yakınsamama açıklaması
    "warn": (ORANGE, True, None),           # özetteki "De-energized ..." satırı
}


def setup_style(root: tk.Tk) -> None:
    """ttk görünümü. Windows'un yerel teması sekmelerin rengini değiştirmeye izin
    vermediği için her platformda aynı görünen 'clam' teması kullanılır."""
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TNotebook", background="#eef1f5", borderwidth=0)
    style.configure("TNotebook.Tab", background=LIGHT, foreground=NAVY,
                    padding=(12, 5), font=("Segoe UI", 10, "bold"))
    style.map("TNotebook.Tab",
              background=[("selected", NAVY), ("active", HOVER)],
              foreground=[("selected", "white")])
    style.configure("Accent.TButton", background=GREEN, foreground="white",
                    font=("Segoe UI", 10, "bold"), padding=(14, 4))
    style.map("Accent.TButton", background=[("active", "#25964a"), ("pressed", "#17602a")])
    style.configure("TLabelframe.Label", foreground=NAVY, font=("Segoe UI", 10, "bold"))
    style.configure("Treeview.Heading", background=LIGHT, foreground=NAVY,
                    font=("Segoe UI", 9, "bold"))
    style.map("Treeview.Heading", background=[("active", HOVER)])
    style.configure("Status.TLabel", padding=(6, 2))
    style.configure("Ok.Status.TLabel", foreground=GREEN, font=("Segoe UI", 9, "bold"))
    style.configure("Bad.Status.TLabel", foreground=RED, font=("Segoe UI", 9, "bold"))


# =============================================================================
# P-V grafiği (Tkinter Canvas; ek kütüphane yok)
# =============================================================================
CURVE_COLORS = ["#1f4e99", "#c0392b", "#1e7b34", "#b35900", "#6a1b9a", "#00838f"]


def _nice_ticks(lo: float, hi: float, count: int = 6) -> list[float]:
    """[lo, hi] aralığında 1-2-5 katlarında yuvarlak eksen değerleri."""
    span = max(hi - lo, 1e-9)
    raw = span / count
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 5, 10) if m * power >= raw)
    first = math.ceil(lo / step - 1e-9)
    return [k * step for k in range(first, int(hi / step + 1e-9) + 1)]


class PVChart(tk.Canvas):
    """Seçilen baralar için P-V eğrisi: yatay eksen toplam yük [MW], düşey |V| [pu]."""

    def __init__(self, master: tk.Misc):
        super().__init__(master, background="white", highlightthickness=1,
                         highlightbackground="#c8cfd8", height=300)
        self.sweep: analysis.SweepResult | None = None
        self.buses: list[str] = []
        self.v_min: float | None = None
        self.bind("<Configure>", lambda _e: self.draw())    # pencere boyutu değişince

    def show(self, sweep: analysis.SweepResult | None, buses: list[str], v_min: float | None) -> None:
        self.sweep, self.buses, self.v_min = sweep, buses[:len(CURVE_COLORS)], v_min
        self.draw()

    def draw(self) -> None:
        self.delete("all")
        width, height = self.winfo_width(), self.winfo_height()
        if width < 200 or height < 120:
            return
        if self.sweep is None or not self.buses:
            self.create_text(width / 2, height / 2, fill="gray",
                             text="Press 'Run sweep' to draw the P-V curve.")
            return
        points = self.sweep.points
        xs = [p.p_load_mw for p in points]
        ys = [p.vm[b] for p in points for b in self.buses]
        if self.v_min is not None:
            ys.append(self.v_min)
        x0, x1 = min(xs), max(xs)
        if x1 - x0 < 1e-9:                          # tek nokta
            x0, x1 = x0 - 1, x1 + 1
        y0, y1 = min(ys) - 0.02, max(ys) + 0.02
        left, right, top, bottom = 62, width - 18, 46, height - 42

        def px(x: float) -> float:
            return left + (x - x0) / (x1 - x0) * (right - left)

        def py(y: float) -> float:
            return bottom - (y - y0) / (y1 - y0) * (bottom - top)

        for t in _nice_ticks(y0, y1):
            self.create_line(left, py(t), right, py(t), fill="#e6eaf0")
            self.create_text(left - 6, py(t), text=f"{t:.2f}", anchor="e", font=("Segoe UI", 9))
        for t in _nice_ticks(x0, x1, max(3, width // 130)):
            self.create_line(px(t), top, px(t), bottom, fill="#e6eaf0")
            self.create_text(px(t), bottom + 5, text=f"{t:g}", anchor="n", font=("Segoe UI", 9))
        self.create_rectangle(left, top, right, bottom, outline="#7f8c9b")
        self.create_text((left + right) / 2, height - 4, anchor="s", text="Total load [MW]",
                         font=("Segoe UI", 9, "bold"))
        self.create_text(12, (top + bottom) / 2, text="|V| [pu]", angle=90, font=("Segoe UI", 9, "bold"))
        st = self.sweep.settings
        self.create_text(left, 4, anchor="nw", fill=NAVY, font=("Segoe UI", 10, "bold"),
                         text=f"P-V curve (stable branch)  -  Q limits {'ON' if st.enforce_q_limits else 'OFF'}, "
                         + ("generators up to Pmax + slack" if self.sweep.scale_generators else "slack only"))
        if self.v_min is not None:
            self.create_line(left, py(self.v_min), right, py(self.v_min), fill="#808080", dash=(6, 4))
            self.create_text(left + 4, py(self.v_min) - 2, anchor="sw", fill="#606060",
                             text=f"Vmin = {self.v_min:g}", font=("Segoe UI", 8))
        legend_x = left
        for color, bus in zip(CURVE_COLORS, self.buses):
            coords = [c for p in points for c in (px(p.p_load_mw), py(p.vm[bus]))]
            if len(points) > 1:
                self.create_line(*coords, fill=color, width=2)
            for x, y in zip(coords[::2], coords[1::2]):
                self.create_oval(x - 2, y - 2, x + 2, y + 2, fill=color, outline=color)
            if self.sweep.at_nose:                  # burun noktası (son çözülebilen yük)
                self.create_oval(coords[-2] - 5, coords[-1] - 5, coords[-2] + 5, coords[-1] + 5,
                                 outline=color, width=2)
            self.create_line(legend_x, 34, legend_x + 18, 34, fill=color, width=3)
            label = self.create_text(legend_x + 22, 34, anchor="w", text=bus, font=("Segoe UI", 9))
            legend_x = self.bbox(label)[2] + 14


# =============================================================================
# Analysis sekmesi
# =============================================================================
class AnalysisPanel(ttk.Frame):
    """Messages'ın sağındaki sekme. Üstte yük çarpanı; altta üç sayfa:
    Critical points, Load sweep (P-V), N-1 contingency. Hesap yapmaz;
    loadflow_analysis fonksiyonlarını çağırıp sonuçlarını gösterir."""

    def __init__(self, master: tk.Misc, app: LoadFlowApp):
        super().__init__(master)
        self.app = app
        self.sweep: analysis.SweepResult | None = None
        self.n1: analysis.N1Result | None = None
        self.stop_requested = False

        bar = ttk.LabelFrame(self, text="Load multiplier (all loads, P and Q, relative to the opened file)",
                             padding=(8, 4))
        bar.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Label(bar, text="Multiplier").pack(side="left")
        self.factor = tk.StringVar(value="1.0")
        entry = ttk.Entry(bar, textvariable=self.factor, width=8)
        entry.pack(side="left", padx=6)
        entry.bind("<Return>", lambda _e: self.apply_multiplier(solve=True))
        ttk.Button(bar, text="Apply", command=self.apply_multiplier).pack(side="left", padx=2)
        ttk.Button(bar, text="Apply & SOLVE", style="Accent.TButton",
                   command=lambda: self.apply_multiplier(solve=True)).pack(side="left", padx=4)
        self.load_label = ttk.Label(bar, text="")
        self.load_label.pack(side="left", padx=12)

        self.pages = ttk.Notebook(self)
        self.pages.pack(fill="both", expand=True, padx=4, pady=4)
        self._build_critical()
        self._build_sweep()
        self._build_n1()

    # --- sayfaların yerleşimi -----------------------------------------------
    @staticmethod
    def _text_label(master: tk.Misc) -> ttk.Label:
        """Pencere genişliğine göre satır kaydıran, birkaç satırlık özet etiketi."""
        label = ttk.Label(master, text="", justify="left", font=("Segoe UI", 9))
        label.pack(fill="x", padx=6, pady=4)
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(300, e.width - 8)))
        return label

    def _build_critical(self) -> None:
        page = ttk.Frame(self.pages)
        self.pages.add(page, text="Critical points")
        self.critical_label = self._text_label(page)
        panes = ttk.Panedwindow(page, orient="horizontal")
        panes.pack(fill="both", expand=True)
        self.component_table = ResultTable(panes, analysis.COMPONENT_COLUMNS,
                                           {"kind": 86, "name": 92, "where": 105, "loading_pct": 78, "status": 76,
                                            "value": 66, "limit": 56, "unit": 42, "margin": 64}, hint=False)
        self.voltage_table = ResultTable(panes, analysis.VOLTAGE_COLUMNS,
                                         {"bus": 80, "vm_pu": 72, "limit": 95, "margin": 85, "status": 120},
                                         hint=False)
        panes.add(self.component_table, weight=3)
        panes.add(self.voltage_table, weight=2)
        panes.bind("<Configure>", lambda e: panes.sashpos(0, int(0.6 * e.width)))

    def _build_sweep(self) -> None:
        page = ttk.Frame(self.pages)
        self.pages.add(page, text="Load sweep (P-V)")
        bar = ttk.Frame(page)
        bar.pack(fill="x", padx=4, pady=4)
        ttk.Label(bar, text="Step").pack(side="left")
        self.step = tk.StringVar(value="0.05")
        ttk.Entry(bar, textvariable=self.step, width=6).pack(side="left", padx=(4, 10))
        ttk.Label(bar, text="Max. multiplier").pack(side="left")
        self.max_factor = tk.StringVar(value="5")
        ttk.Entry(bar, textvariable=self.max_factor, width=6).pack(side="left", padx=(4, 10))
        self.scale_gens = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Scale generators too (up to Pmax)",
                        variable=self.scale_gens).pack(side="left", padx=4)
        ttk.Button(bar, text="Run sweep", style="Accent.TButton", command=self.run_sweep).pack(side="left", padx=8)
        ttk.Button(bar, text="Export sweep (CSV)...", command=self.export_sweep).pack(side="left")
        self.sweep_stop = ttk.Button(bar, text="Stop", command=self.cancel, state="disabled")
        self.sweep_stop.pack(side="left", padx=8)
        self.sweep_label = self._text_label(page)

        body = ttk.Panedwindow(page, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        ttk.Label(left, text="Buses to plot (max. 6,\nweakest first; Ctrl+click)").pack(anchor="w")
        box = ttk.Frame(left)
        box.pack(fill="both", expand=True)
        self.bus_list = tk.Listbox(box, selectmode="extended", exportselection=False, width=20)
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.bus_list.yview)
        self.bus_list.configure(yscrollcommand=scroll.set)
        self.bus_list.pack(side="left", fill="both", expand=True)
        scroll.pack(side="left", fill="y")
        self.bus_list.bind("<<ListboxSelect>>", lambda _e: self.draw_chart())
        self.chart = PVChart(body)
        self.event_table = ResultTable(body, analysis.EVENT_COLUMNS, {"factor": 60, "p_load_mw": 80, "event": 420},
                                       hint=False)
        body.add(left, weight=0)
        body.add(self.chart, weight=3)
        body.add(self.event_table, weight=2)

        def place_sashes(event: tk.Event[Any]) -> None:
            body.sashpos(0, 160)
            body.sashpos(1, int(0.64 * event.width))
        body.bind("<Configure>", place_sashes)

    def _build_n1(self) -> None:
        page = ttk.Frame(self.pages)
        self.pages.add(page, text="N-1 contingency")
        bar = ttk.Frame(page)
        bar.pack(fill="x", padx=4, pady=4)
        ttk.Button(bar, text="Run N-1", style="Accent.TButton", command=self.run_n1).pack(side="left")
        ttk.Button(bar, text="Export N-1 (CSV)...", command=self.export_n1).pack(side="left", padx=6)
        self.n1_stop = ttk.Button(bar, text="Stop", command=self.cancel, state="disabled")
        self.n1_stop.pack(side="left", padx=4)
        ttk.Label(bar, text="Opens every line, transformer and generator one at a time.",
                  foreground="gray").pack(side="left", padx=8)
        self.n1_label = self._text_label(page)
        self.n1_table = ResultTable(page, analysis.N1_COLUMNS, {"rank": 35, "kind": 80, "where": 115, "result": 110, "new": 70,
                                    "lost_mw": 72, "max_loading": 90, "max_branch": 100, "vmin": 80,
                                    "vmin_bus": 65, "details": 900})
        self.n1_table.pack(fill="both", expand=True)

    # --- ana pencereden gelen olaylar ----------------------------------------
    def clear(self) -> None:
        """Yeni vaka açıldı: bütün analiz sonuçları silinir."""
        self.sweep, self.n1 = None, None
        self.component_table.set_rows([])
        self.voltage_table.set_rows([])
        self.event_table.set_rows([])
        self.n1_table.set_rows([])
        self.bus_list.delete(0, "end")
        self.chart.show(None, [], None)
        self.critical_label.configure(text="Press SOLVE to see the most loaded components and the critical buses.",
                                      foreground="black")
        self.sweep_label.configure(text="Increases all loads step by step from their present values until the load "
                                   "flow has no solution. Uses the solver settings above (Q limits included).",
                                   foreground="black")
        self.n1_label.configure(text="Uses the solver settings above (Q limits included).", foreground="black")
        self._update_load()

    def on_case_changed(self) -> None:
        """Vaka düzenlendi: gösterilen analizler artık eski vakaya ait."""
        for label, shown in ((self.critical_label, bool(self.component_table.rows)),
                             (self.sweep_label, self.sweep is not None), (self.n1_label, self.n1 is not None)):
            text = str(label.cget("text"))
            if shown and not text.startswith("OUTDATED"):
                label.configure(text="OUTDATED: the case was modified after this analysis; run it again.\n" + text,
                                foreground=ORANGE)
        self._update_load()

    def _update_load(self) -> None:
        case = self.app.case
        self.factor.set(f"{case.load_scale:g}")
        rows = [r for r in case.tables.get("Load", []) if core.in_service(r)]
        self.load_label.configure(text=f"Present: x {case.load_scale:g}   |   Total load in the tables: "
                                  f"{sum(r['p_mw'] for r in rows):.2f} MW, {sum(r['q_mvar'] for r in rows):.2f} MVAr")

    def show_result(self, result: core.LoadFlowResult) -> None:
        components = analysis.component_loading(self.app.case, result)
        voltages = analysis.voltage_margins(self.app.case, result)
        self.component_table.set_rows(components)
        self.voltage_table.set_rows(voltages)
        lines = [] if result.shown == "none" else analysis.critical_summary(components, voltages)
        if not result.converged:
            lines = [result.message] + (["Shown below: the last converged Q-limit pass, not this case's solution."]
                                        if result.shown == "previous" else []) + result.diagnosis + lines
        self.critical_label.configure(text="\n".join(lines), foreground="black" if result.converged else RED)

    # --- komutlar ------------------------------------------------------------
    def apply_multiplier(self, solve: bool = False) -> None:
        if self.app.analysis_running:
            return
        try:
            factor = float(self.factor.get().replace(",", "."))
            if factor != self.app.case.load_scale:
                count = core.scale_loads(self.app.case, factor)
                self.app.on_case_changed("Load", f"{count} loads set to x {factor:g} of the opened file")
                self.app.log(f"Load multiplier: x {factor:g} applied to {count} loads")
        except ValueError:
            messagebox.showerror("Load multiplier", "Enter a positive number, e.g. 1.2", parent=self)
            return
        if solve:
            self.app.on_run(stay=True)
            self.pages.select(0)

    def cancel(self) -> None:
        self.stop_requested = True

    def _run(self, work: Any, label: ttk.Label, stop: ttk.Button) -> Any:
        """Uzun süren bir analizi çalıştırır. work(progress) sonucu döndürür.

        Hesap aynı iş parçacığında yapılır; her adımda update() çağrılarak pencerenin
        donması önlenir. Bu sırada Stop dışındaki düğmeler grab_set ile kilitlenir."""
        def progress(text: str) -> bool:
            label.configure(text=text + " ...", foreground="black")
            self.app.update()
            return not self.stop_requested

        if self.app.analysis_running:
            return None
        self.stop_requested = False
        self.app.analysis_running = True
        stop.configure(state="normal")
        stop.grab_set()
        try:
            return work(progress)
        except ValueError as e:                     # doğrulama hatası / baz durum yakınsamıyor
            label.configure(text=str(e), foreground=RED)
            self.app.log(f"  {e}", "error")
            messagebox.showerror("Analysis", str(e), parent=self)
        except Exception as e:                      # beklenmeyen: program çökmesin
            label.configure(text=f"{type(e).__name__}: {e}", foreground=RED)
            messagebox.showerror("Unexpected error", f"{type(e).__name__}: {e}", parent=self)
        finally:
            stop.grab_release()
            stop.configure(state="disabled")
            self.app.analysis_running = False
        return None

    def run_sweep(self) -> None:
        settings = self.app._read_settings()
        if settings is None:
            return
        try:
            step = float(self.step.get().replace(",", "."))
            max_factor = float(self.max_factor.get().replace(",", "."))
        except ValueError:
            messagebox.showerror("Load sweep", "Step and max. multiplier must be numbers.", parent=self)
            return
        self.app.log("=== Load sweep", "header")
        result = self._run(lambda progress: analysis.load_sweep(
            self.app.case, settings, step, max_factor, self.scale_gens.get(), progress),
            self.sweep_label, self.sweep_stop)
        if result is None:
            return
        self.sweep = result
        lines = analysis.sweep_summary(result)
        self.sweep_label.configure(text="\n".join(lines), foreground="black")
        for line in lines:
            self.app.log("  " + line)
        self.event_table.set_rows(result.events)
        self.bus_list.delete(0, "end")
        for bus in result.weakest:
            self.bus_list.insert("end", bus)
        self.bus_list.selection_set(0, min(2, len(result.weakest) - 1))
        self.draw_chart()

    def draw_chart(self) -> None:
        if self.sweep is None:
            return
        buses = [self.sweep.weakest[i] for i in self.bus_list.curselection()]
        limits = {r["name"]: r["min_vm_pu"] for r in self.app.case.tables["Node"]}
        self.chart.show(self.sweep, buses, limits.get(buses[0]) if buses else None)

    def run_n1(self) -> None:
        settings = self.app._read_settings()
        if settings is None:
            return
        self.app.log("=== N-1 contingency analysis", "header")
        result = self._run(lambda progress: analysis.n1_analysis(self.app.case, settings, progress),
                           self.n1_label, self.n1_stop)
        if result is None:
            return
        self.n1 = result
        self.n1_table.set_rows(result.rows)
        self.n1_label.configure(text="\n".join(result.summary()), foreground="black")
        for line in result.summary():
            self.app.log("  " + line)

    def _export(self, what: str, suffix: str, write: Any) -> None:
        """Dosya adını sorar ve write(path) ile yazar."""
        path = filedialog.asksaveasfilename(
            parent=self, title=f"Export {what}", defaultextension=".csv",
            initialfile=f"{self.app._file_stem()}_{suffix}.csv", filetypes=[("CSV files", "*.csv")])
        if not path:
            return
        try:
            write(path)
        except OSError as e:
            messagebox.showerror("Export error", str(e), parent=self)
            return
        self.app.log(f"{what} exported: {path}")
        self.app._set_status(f"{what} exported: {path}")

    def export_sweep(self) -> None:
        sweep = self.sweep
        if sweep is None:
            messagebox.showinfo("Export sweep", "Run the sweep first.", parent=self)
            return
        self._export("Load sweep", "sweep", lambda path: analysis.export_sweep_csv(sweep, path))

    def export_n1(self) -> None:
        n1 = self.n1
        if n1 is None:
            messagebox.showinfo("Export N-1", "Run the N-1 analysis first.", parent=self)
            return
        self._export("N-1 results", "n1", lambda path: analysis.export_n1_csv(n1, path))


# =============================================================================
# Ana pencere
# =============================================================================
class LoadFlowApp(tk.Tk):

    def __init__(self) -> None:
        super().__init__()
        setup_style(self)
        self.geometry("1200x760")
        self.minsize(900, 550)
        self.case: core.Case = core.empty_case()
        self.written_files: set[str] = set()   # bu oturumda kaydettiğimiz dosyalar (Save sorusu)
        self.scenario_root: Path | None = None # senaryoların yazıldığı klasör
        self.analysis_running = False                      # tarama / N-1 sürerken diğer komutlar kapalı
        self.tables: dict[str, TableFrame] = {}
        self.status = tk.StringVar(value="Open a case: File → Open")
        self._build_menu()
        self._build_toolbar()
        self._build_notebook()
        self.status_label = ttk.Label(self, textvariable=self.status, relief="sunken",
                                      anchor="w", style="Status.TLabel")
        self.status_label.pack(side="bottom", fill="x")
        self._rebuild_tabs()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # --- yerleşim ----------------------------------------------------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)
        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="New case", command=self.on_new)
        file_menu.add_command(label="Open...", accelerator="Ctrl+O", command=self.on_open)
        file_menu.add_command(label="Save", accelerator="Ctrl+S", command=self.on_save)
        file_menu.add_command(label="Save as...",
                              command=lambda: self.on_save(save_as=True))
        file_menu.add_separator()
        file_menu.add_command(label="Export results (CSV)...", command=self.on_export_results)
        file_menu.add_command(label="Save scenario...", command=self.on_save_scenario)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.on_close)
        menubar.add_cascade(label="File", menu=file_menu)
        analysis_menu = tk.Menu(menubar, tearoff=False)
        analysis_menu.add_command(label="Validate", command=self.on_validate)
        analysis_menu.add_command(label="Check Y-bus", command=self.on_check_ybus)
        analysis_menu.add_command(label="Export Y-bus (CSV)...", command=self.on_export_ybus)
        analysis_menu.add_command(label="Solve", accelerator="F5", command=self.on_run)
        menubar.add_cascade(label="Analysis", menu=analysis_menu)
        self.config(menu=menubar)
        self.bind("<Control-o>", lambda _e: self.on_open())
        self.bind("<Control-s>", lambda _e: self.on_save())
        self.bind("<F5>", lambda _e: self.on_run())

    def _build_toolbar(self) -> None:
        top = ttk.Frame(self, padding=(8, 6))
        top.pack(fill="x")
        ttk.Button(top, text="Open case", command=self.on_open).pack(side="left")
        ttk.Button(top, text="Save", command=self.on_save).pack(side="left", padx=4)
        ttk.Button(top, text="Save scenario...", command=self.on_save_scenario).pack(side="left")
        self.info = ttk.Label(top, text="")
        self.info.pack(side="left", padx=10)

        solver = ttk.LabelFrame(self, text="Solver settings", padding=(8, 4))
        solver.pack(fill="x", padx=8)
        self.method = tk.StringVar(value=core.SolverMethod.NEWTON_RAPHSON)
        ttk.Label(solver, text=f"Method: {core.SolverMethod.NEWTON_RAPHSON}").pack(side="left", padx=(0, 12))
        ttk.Label(solver, text="Tolerance [pu]").pack(side="left")
        self.tol = tk.StringVar(value=str(core.DEFAULT_TOLERANCE))
        ttk.Entry(solver, textvariable=self.tol, width=8).pack(side="left", padx=(4, 12))
        ttk.Label(solver, text="Max. iterations").pack(side="left")
        self.max_iter = tk.StringVar(value=str(core.DEFAULT_MAX_ITER))
        ttk.Entry(solver, textvariable=self.max_iter, width=5).pack(side="left", padx=(4, 12))
        self.flat = tk.BooleanVar(value=True)
        ttk.Checkbutton(solver, text="Flat start", variable=self.flat).pack(side="left")
        self.qlim = tk.BooleanVar(value=False)
        ttk.Checkbutton(solver, text="Enforce Q limits (PV→PQ)", variable=self.qlim).pack(side="left", padx=8)
        ttk.Button(solver, text="SOLVE", style="Accent.TButton",
                   command=self.on_run).pack(side="right")
        ttk.Button(solver, text="Validate", command=self.on_validate).pack(side="right", padx=4)

    def _build_notebook(self) -> None:
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=6)

        # Results sekmesi: üstte özet, altta Buses / Branches tabloları
        self.results_frame = ttk.Frame(self.notebook)
        self.summary = tk.Text(self.results_frame, height=7, font=("Consolas", 10),
                               wrap="word", relief="flat", background="#f4f4f4")
        self.summary.pack(fill="x", padx=4, pady=(4, 0))
        self.summary.tag_configure("ok", foreground=GREEN, font=("Consolas", 11, "bold"))
        self.summary.tag_configure("bad", foreground="white", background=RED,
                                   font=("Consolas", 11, "bold"))
        self.summary.tag_configure("bold", font=("Consolas", 10, "bold"))
        self.summary.tag_configure("warn", foreground=ORANGE, font=("Consolas", 10, "bold"))
        inner = ttk.Notebook(self.results_frame)
        inner.pack(fill="both", expand=True, padx=4, pady=4)
        self.bus_results = ResultTable(inner, core.BUS_RESULT_COLUMNS)
        self.branch_results = ResultTable(inner, core.BRANCH_RESULT_COLUMNS)
        inner.add(self.bus_results, text="Buses")
        inner.add(self.branch_results, text="Branches")
        self.result: core.LoadFlowResult | None = None
        self.result_outdated = False    # sonuçtan sonra vaka değişti mi? (CSV özetine yazılır)
        self.analysis_panel = AnalysisPanel(self.notebook, self)
        self._clear_results()

        self.log_frame = ttk.Frame(self.notebook)
        self.log_text = ScrolledText(self.log_frame, font=("Consolas", 10), wrap="none")
        self.log_text.pack(fill="both", expand=True)
        for tag, (color, bold, bg) in LOG_TAGS.items():
            self.log_text.tag_configure(tag, foreground=color, background=bg or "",
                                        font=("Consolas", 10, "bold") if bold else ("Consolas", 10))

    def _rebuild_tabs(self) -> None:
        """Vakadaki bölümlere göre sekmeleri baştan oluşturur."""
        for frame in self.tables.values():
            self.notebook.forget(frame)
            frame.destroy()
        self.tables.clear()
        for fixed in (self.results_frame, self.log_frame, self.analysis_panel):
            if str(fixed) in self.notebook.tabs():
                self.notebook.forget(fixed)
        for section in self.case.sections():
            frame = TableFrame(self.notebook, self, section)
            self.notebook.add(frame, text=section)
            self.tables[section] = frame
            frame.refresh()
        self.notebook.add(self.results_frame, text="Results")
        self.notebook.add(self.log_frame, text="Messages")
        self.notebook.add(self.analysis_panel, text="Analysis")
        self._update_info()

    # --- ortak yardımcılar -------------------------------------------------
    def _update_info(self) -> None:
        self.info.configure(text=core.case_summary(self.case))
        star = " *" if self.case.modified else ""
        self.title(f"{core.APP_NAME} v{core.APP_VERSION} — {self.case.name}{star}")

    def log(self, text: str, tag: str = "") -> None:
        """Messages sekmesine bir satır ekler; tag: LOG_TAGS'teki renk/biçim."""
        if tag == "header" and self.log_text.index("end-1c") != "1.0":
            self.log_text.insert("end", "\n")             # bölümler arasında boş satır
        self.log_text.insert("end", text + "\n", tag or ())
        self.log_text.see("end")

    def _set_status(self, text: str, kind: str = "") -> None:
        """Durum çubuğu; kind: "ok" (yeşil), "bad" (kırmızı) ya da normal."""
        self.status.set(text)
        style = {"ok": "Ok.Status.TLabel", "bad": "Bad.Status.TLabel"}.get(kind, "Status.TLabel")
        self.status_label.configure(style=style)

    def _set_summary(self, lines: list[tuple[str, str]]) -> None:
        """Özet kutusunu (metin, etiket) satırlarıyla doldurur."""
        self.summary.configure(state="normal", height=max(8, min(13, len(lines) + 2)))
        self.summary.delete("1.0", "end")
        for text, tag in lines:
            self.summary.insert("end", text + "\n", tag)
        self.summary.configure(state="disabled")

    def _clear_results(self) -> None:
        self.result = None
        self.result_outdated = False
        self.bus_results.set_rows([])
        self.branch_results.set_rows([])
        self._set_summary([("No results yet. Open a case and press SOLVE.", "")])
        self.analysis_panel.clear()

    def on_case_changed(self, section: str, message: str, all_tables: bool = False) -> None:
        """Her düzenlemeden sonra tablolar tarafından çağrılır. Bara adı
        değişince/silinince diğer sekmeler de etkilendiği için hepsi yenilenir."""
        if core.mark_modified(self.case):
            self.log("Note: the case was modified, so the reference results in the "
                     "file (Result_*) are no longer valid and were discarded.")
        targets = list(self.tables.values()) if all_tables else [self.tables[section]]
        for frame in targets:
            frame.refresh()
        if self.result is not None:
            self.result_outdated = True
            self.summary.configure(state="normal")
            if not self.summary.get("1.0", "1.end").startswith("OUTDATED"):
                self.summary.insert("1.0", "OUTDATED: the case was modified after this "
                                    "solution. Press SOLVE again.\n", "warn")
            self.summary.configure(state="disabled")
        self.analysis_panel.on_case_changed()
        self._set_status(message)
        self._update_info()

    def _confirm_discard(self) -> bool:
        """Kaydedilmemiş değişiklik varsa sorar. Devam edilebilirse True."""
        if not self.case.modified:
            return True
        answer = messagebox.askyesnocancel(
            "Unsaved changes", "Save changes before continuing?", parent=self)
        if answer is None:
            return False
        if answer:
            return self.on_save()
        return True

    # --- dosya -----------------------------------------------------------
    def on_new(self) -> None:
        if self.analysis_running or not self._confirm_discard():
            return
        self.case = core.empty_case()
        self.scenario_root = None
        self._clear_results()
        self._rebuild_tabs()
        self._set_status("New empty case. Set Sbase/f on the Network tab, then add buses.")

    def on_open(self) -> None:
        if self.analysis_running or not self._confirm_discard():
            return
        path = filedialog.askopenfilename(
            parent=self, title="Open case file",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            case = core.load_case(path)
        except ValueError as e:
            messagebox.showerror("Load error", str(e), parent=self)
            return
        self.case = case
        self.scenario_root = None
        self._clear_results()
        self._rebuild_tabs()
        self.log(f"=== Opened: {path}", "header")
        self.log(core.case_summary(case))
        if case.reference:
            self.log("The file contains reference results (Result_*); kept for comparison.")
        self._log_validation()
        self._set_status(f"Opened: {path}")

    def on_save(self, save_as: bool = False) -> bool:
        """Kaydeder. AÇILAN dosyanın üzerine ilk kez yazmadan önce sorar (v8):
        baz vaka yanlışlıkla kaybolmasın. No -> Save as penceresi."""
        if self.analysis_running:
            return False
        path = self.case.source_path
        if path and not save_as and path not in self.written_files and self.case.modified:
            answer = messagebox.askyesnocancel(
                "Overwrite the original case?", f"{Path(path).name} is the file you opened. Overwrite it "
                "with the modified case?\n\nYes: overwrite    No: save under another name", parent=self)
            if answer is None:
                return False
            save_as = not answer
        if save_as or not path:
            path = filedialog.asksaveasfilename(
                parent=self, title="Save case", defaultextension=".json",
                filetypes=[("JSON files", "*.json")]) or ""
            if not path:
                return False
        try:
            core.save_case(self.case, path)
        except OSError as e:
            messagebox.showerror("Save error", str(e), parent=self)
            return False
        self.written_files.add(str(path))
        self._update_info()
        self._set_status(f"Saved: {path}")
        return True

    def on_close(self) -> None:
        if self.analysis_running:                               # önce süren analizi durdur
            self.analysis_panel.cancel()
            return
        if self._confirm_discard():
            self.destroy()

    # --- analiz ----------------------------------------------------------
    def _log_validation(self) -> list[str]:
        errors, warnings = core.validate_case(self.case)
        # topoloji notları (enerjisiz baralar, slack seçimi) kendi renkleriyle
        kinds = {}
        if not errors:
            kinds = {text: kind for kind, text in core.analyse_topology(self.case).notes}
        for w in warnings:
            self.log(f"  [warning] {w}", kinds.get(w, "warning"))
        for e in errors:
            self.log(f"  [ERROR]   {e}", "error")
        if not errors and not warnings:
            self.log("  Validation: no problems found.")
        return errors

    def on_validate(self) -> None:
        self.log("=== Validation", "header")
        errors = self._log_validation()
        self.notebook.select(self.log_frame)
        if errors:
            messagebox.showwarning("Validation", f"{len(errors)} error(s) found; "
                                   "see the Messages tab for details.", parent=self)

    def _build_ybus(self) -> tuple[core.NetworkModel, Any] | None:
        """Doğrulamadan geçerse (model, Y-bus) döndürür, yoksa kullanıcıyı uyarır."""
        errors, _warnings = core.validate_case(self.case)
        if errors:
            self.log("=== Y-bus: the case has validation errors", "header")
            for e in errors:
                self.log(f"  [ERROR]   {e}", "error")
            self.notebook.select(self.log_frame)
            messagebox.showerror("Y-bus", "Fix the validation errors first "
                                 "(see the Messages tab).", parent=self)
            return None
        model = core.build_model(self.case)
        return model, core.build_ybus(model)

    def on_check_ybus(self) -> None:
        built = self._build_ybus()
        if built is None:
            return
        model, Y = built
        self.log("=== Y-bus", "header")
        for line in core.ybus_summary(model, Y):
            self.log(line)
        check = core.check_ybus_against_reference(self.case)
        if check is None:
            self.log("  No reference results in the case; comparison skipped.")
        else:
            verdict = "OK" if max(check) < 1e-4 else "MISMATCH"
            self.log(f"  Reference solution inserted into our Y-bus: max |dP| = "
                     f"{check[0]:.2e} MW, max |dQ| = {check[1]:.2e} MVAr  -> {verdict}")
        self.notebook.select(self.log_frame)

    def on_export_ybus(self) -> None:
        built = self._build_ybus()
        if built is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self, title="Export Y-bus (non-zero elements)", defaultextension=".csv",
            initialfile=f"{self._file_stem()}_ybus.csv", filetypes=[("CSV files", "*.csv")])
        if not path:
            return
        try:
            core.export_ybus_csv(built[0], built[1], path)
        except OSError as e:
            messagebox.showerror("Export error", str(e), parent=self)
            return
        self._set_status(f"Y-bus exported: {path}")
        self.log(f"Y-bus exported (non-zero elements only): {path}")

    def _file_stem(self) -> str:
        """Dışa aktarılan dosyalar için varsayılan ad: açık dosyanın adı."""
        return Path(self.case.source_path).stem if self.case.source_path else "case"

    def on_export_results(self) -> None:
        """File -> Export results (CSV): <ad>_buses.csv, <ad>_branches.csv, <ad>_summary.txt.
        Yakınsamamış ya da güncel olmayan sonuç için önce uyarı sorulur; yazılırsa
        özet dosyasının başında NOT CONVERGED / OUTDATED yazar."""
        if self.result is None:
            messagebox.showinfo("Export results", "There are no results yet. Press SOLVE first.",
                                parent=self)
            return
        problems = []
        if not self.result.converged:
            problems.append("The load flow did NOT converge; the results are not valid.")
        if self.result_outdated:
            problems.append("The case was modified after this solution (OUTDATED).")
        if problems and not messagebox.askokcancel(
                "Export results", "\n".join(problems) + "\n\nExport anyway? The summary file "
                "will be marked accordingly.", icon="warning", parent=self):
            return
        path = filedialog.asksaveasfilename(
            parent=self, title="Export results (base name for the CSV files)",
            defaultextension=".csv", initialfile=f"{self._file_stem()}.csv",
            filetypes=[("CSV files", "*.csv")])
        if not path:
            return
        try:
            files = core.export_results_csv(self.case, self.result, path,
                                            outdated=self.result_outdated)
        except OSError as e:
            messagebox.showerror("Export error", str(e), parent=self)
            return
        self.log(f"=== Results exported to {Path(path).parent}", "header")
        for f in files:
            self.log(f"  {f.name}")
        self._set_status(f"Results exported: {', '.join(f.name for f in files)}")

    def on_save_scenario(self) -> None:
        """Senaryoyu <vaka klasörü>/scenarios/<ad>/ altına kaydeder ve
        scenarios/scenarios.csv'ye bir satır ekler. Sonuç yoksa ya da güncel
        değilse önce çözer (yakınsamayan senaryo da kaydedilir)."""
        if self.analysis_running:
            return
        if not self.case.tables["Node"]:
            messagebox.showinfo("Save scenario", "Open a case first.", parent=self)
            return
        if self.result is None or self.result_outdated:
            self.on_run()
            if self.result is None or self.result_outdated:   # çözülemedi (doğrulama hatası)
                return
        name = simpledialog.askstring("Save scenario", "Scenario name (e.g. Line 5 out + 10% load):",
                                      parent=self)
        if name is None:
            return
        name = analysis.safe_name(name)
        root = self._scenario_folder()
        if root is None:
            return
        if name and (root / name).exists() and not messagebox.askyesno(
                "Save scenario", f"Scenario '{name}' already exists. Replace it?", parent=self):
            return
        try:
            folder = analysis.save_scenario(self.case, self.result, name, root)
        except PermissionError as e:
            messagebox.showerror("Save scenario", f"A file could not be written. If it is open in Excel, "
                                 f"close it and try again.\n\n{e}", parent=self)
            return
        except (OSError, ValueError) as e:
            messagebox.showerror("Save scenario", str(e), parent=self)
            return
        self.log(f"=== Scenario saved: {name}", "header")
        self.log(f"  {folder}")
        self.log(f"  {root / 'scenarios.csv'}  (one row per scenario)")
        self._set_status(f"Scenario '{name}' saved in {root}")

    def _scenario_folder(self) -> Path | None:
        """İlk senaryoda belirlenir: açılan vakanın yanındaki 'scenarios' klasörü.
        Vaka zaten kaydedilmiş bir senaryoysa aynı klasör kullanılır. Dosyası olmayan
        yeni vakada klasör sorulur."""
        if self.scenario_root is None:
            if self.case.source_path:
                parent = Path(self.case.source_path).resolve().parent
                self.scenario_root = parent.parent if parent.parent.name == "scenarios" else parent / "scenarios"
            else:
                chosen = filedialog.askdirectory(parent=self, title="Folder for the scenarios")
                if not chosen:
                    return None
                self.scenario_root = Path(chosen) / "scenarios"
        return self.scenario_root

    def _read_settings(self) -> core.SolverSettings | None:
        try:
            tol = float(self.tol.get())
            max_iter = int(self.max_iter.get())
            if tol <= 0 or max_iter < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("Settings error", "Tolerance must be a positive number and "
                                 "max. iterations an integer of at least 1.", parent=self)
            return None
        return core.SolverSettings(method=self.method.get(), tolerance=tol,
                                   max_iter=max_iter, flat_start=self.flat.get(),
                                   enforce_q_limits=self.qlim.get())

    def on_run(self, stay: bool = False) -> None:
        """SOLVE. stay = True: bulunulan sekmede kalır (Analysis -> Apply & SOLVE)."""
        if self.analysis_running:
            return
        settings = self._read_settings()
        if settings is None:
            return
        if not stay:
            self.notebook.select(self.log_frame)
        self.log(f"=== Solve: {settings.method}, tol={settings.tolerance:g}, "
                 f"max. iter={settings.max_iter}"
                 + (", Q limits enforced" if settings.enforce_q_limits else ""), "header")
        self.config(cursor="watch")
        self.update_idletasks()
        try:
            result = core.run_load_flow(self.case, settings, progress=self._on_progress)
        except NotImplementedError as e:
            self.log(f"  {e}")
            messagebox.showinfo("Not available yet", str(e), parent=self)
            return
        except ValueError as e:                     # doğrulama hatası vb.
            self.log(f"  {e}", "error")
            messagebox.showerror("Cannot solve", str(e), parent=self)
            return
        except Exception as e:                      # beklenmeyen: program çökmesin
            self.log(f"  Unexpected error: {type(e).__name__}: {e}", "error")
            messagebox.showerror("Unexpected error", f"{type(e).__name__}: {e}", parent=self)
            return
        finally:
            self.config(cursor="")
        self.show_result(result, stay)

    def _on_progress(self, iteration: int, max_mismatch: float) -> None:
        self.log(f"  iter {iteration:2d}: max |mismatch| = {max_mismatch:.3e} pu")
        self.update_idletasks()

    def show_result(self, result: core.LoadFlowResult, stay: bool = False) -> None:
        """Sonuçları Results sekmesine (özet + bara ve dal tabloları) yazar,
        kısa bir özeti de Messages sekmesine ekler."""
        self.result = result
        self.result_outdated = False
        summary = core.result_summary(self.case, result)
        tagged = [(summary[0], "ok" if result.valid else "bad")]
        for line in summary[1:]:
            tagged.append((line, "bold" if line.startswith("TOTAL LOSSES") else "warn" if line.startswith(
                ("De-energized", "Operating limits", "TABLES", "Diagnosis")) else ""))
        log_lines = [(text, tag) for text, tag in tagged[1:]
                     if tag or text.startswith("Reference")]
        if result.notes:
            tagged.append((f"{len(result.notes)} note(s) (de-energized buses, slack selection, "
                           "Q limits) - see the Messages tab.", "bold"))
        self._set_summary(tagged)
        self.bus_results.set_rows(core.bus_result_rows(self.case, result))
        self.branch_results.set_rows(core.branch_result_rows(result))
        self.log("  " + summary[0], "ok" if result.valid else "bad")
        for line, tag in log_lines:
            self.log("  " + line, "warn" if tag == "warn" else "")
        # topoloji (enerjisiz baralar, slack seçimi) ve Q limiti notları, türüne göre renkli
        labels = {core.NOTE_DEENERGIZED: "DE-ENERGIZED", core.NOTE_SLACK: "slack",
                  core.NOTE_QLIMIT: "Q limits", core.NOTE_WARNING: "note"}
        for kind, note in result.notes:
            self.log(f"  [{labels.get(kind, 'note')}] {note}", kind)
        self.analysis_panel.show_result(result)
        if not stay:
            self.notebook.select(self.results_frame)
        self._set_status(result.message, "ok" if result.valid else "bad")
        if not result.valid:
            messagebox.showwarning("Not converged", "\n\n".join([result.message] + result.diagnosis), parent=self)


# =============================================================================
# MODULE 9 : GİRİŞ NOKTASI
# =============================================================================
def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--test":
        sys.exit(1 if core.run_tests(args[1:]) else 0)
    if len(args) == 1:
        sys.exit(core.run_headless(args[0]))
    LoadFlowApp().mainloop()


if __name__ == "__main__":
    main()
