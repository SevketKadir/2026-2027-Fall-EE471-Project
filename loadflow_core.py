"""
EE471 Power System Analysis I - Dönem Projesi
Newton-Raphson Yük Akışı Aracı  --  ÇEKİRDEK (hesap + dosya işlemleri)
=====================================================================

Bu dosya arayüzden (loadflow_app.py) bağımsızdır: tkinter import etmez.
Böylece komut satırından test edilebilir:

    python loadflow_core.py vaka.json          -> vakayı okur, özet + doğrulama
    python loadflow_core.py --test vaka.json   -> sonucu dosyadaki referans çözümle karşılaştırır

Modüller (rehberdeki numaralandırma korundu):
    MODULE 0 : importlar ve sabitler
    MODULE 1 : veri modeli (Case, şema, çözücü ayarları, sonuç yapısı)
    MODULE 2 : giriş/çıkış (JSON okuma/yazma, satır ekleme/silme yardımcıları)
    MODULE 3 : doğrulama ve bara indeksleme
    MODULE 4 : şebeke matrisleri (birim dönüşümleri, Y-bus)
    MODULE 5 : güç akışı denklemleri, Jacobian
    MODULE 6 : çözücüler (Newton-Raphson)
    MODULE 7 : son işlemler (dal akışları, kayıplar, referansla karşılaştırma)
    MODULE 9 : komut satırı ve testler
Analiz araçları (kritik noktalar, yük taraması, N-1, senaryo kaydı) loadflow_analysis.py'dedir.

Veri modeli kararı (iki katman):
  1) HAM TABLOLAR: JSON'daki her bölüm (Node, Line, Transformer...) aynı alan
     adlarıyla "satır listesi" olarak tutulur. Arayüz bunları düzenler,
     save_case aynı formatta geri yazar. Birimler dosyadaki gibidir
     (ohm/km, nF/km, vk %, MW, MVAr).
  2) pu MODELİ: build_model() ham tabloları pu dizilerine çevirir.
     Birim dönüşümlerini bilen TEK yer orası olacak.

JSON formatı "sütun bazlı"dır:
    {"Line": {"id": [0, 1], "r_ohm_per_km": [3.5, 9.8], ...}}
Biz bunu "satır bazlı"ya çeviririz:
    tables["Line"] = [{"id": 0, "r_ohm_per_km": 3.5, ...},
                      {"id": 1, "r_ohm_per_km": 9.8, ...}]
Elemanlar baraya NUMARA ile değil İSİM ile bağlanır ("node": "Bus 2").
"""

# =============================================================================
# MODULE 0 : IMPORTLAR VE SABİTLER
# =============================================================================
from __future__ import annotations

import copy
import json
import math
import re
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
import scipy.sparse as sp  # type: ignore[import-untyped]  # seyrek (sparse) matrisler: Y-bus ve Jacobian
import scipy.sparse.linalg as spla  # type: ignore[import-untyped]  # seyrek LU (SuperLU)

APP_NAME = "EE471 Load Flow Tool"
APP_VERSION = "0.9.0"

DEFAULT_TOLERANCE = 1e-6      # pu cinsinden en büyük |mismatch|
DEFAULT_MAX_ITER = 20
DEG2RAD = math.pi / 180.0
RAD2DEG = 180.0 / math.pi

RESULT_PREFIX = "Result_"     # bu önekle başlayan bölümler referans sonuçtur


# =============================================================================
# MODULE 1 : VERİ MODELİ
# =============================================================================

# Bilinen bölümlerin şeması: alan adı -> (python tipi, yeni satır için varsayılan).
# Sözlüğün sırası, yeni satır eklerken ve dosyada eksik sütun tamamlarken
# kullanılır. Şemada OLMAYAN alanlar silinmez; tipi verilerden tahmin edilir.
# "in_service" bazı bölümlerde dosyada yok; eklenince elemanı devre dışı
# bırakabilmek mümkün olur (varsayılan True = dosyadaki davranışın aynısı).
SCHEMA: dict[str, dict[str, tuple[type, Any]]] = {
    "Network": {
        "schema_version": (str, "v2"), "name": (str, "New case"),
        "base_mva": (float, 100.0), "f_hz": (float, 50.0),
    },
    "Node": {
        "id": (int, 0), "name": (str, ""), "base_kv": (float, 154.0),
        "node_type": (str, "b"), "bus_type": (str, "pq"),
        "min_vm_pu": (float, 0.94), "max_vm_pu": (float, 1.06),
        "in_service": (bool, True),
    },
    "ExternalGrid": {
        "id": (int, 0), "node": (str, ""), "vm_pu": (float, 1.0),
        "va_degree": (float, 0.0), "min_p_mw": (float, 0.0),
        "max_p_mw": (float, 0.0), "min_q_mvar": (float, 0.0),
        "max_q_mvar": (float, 0.0), "name": (str, ""),
        "in_service": (bool, True),
    },
    "Generator": {
        "id": (int, 0), "node": (str, ""), "p_mw": (float, 0.0),
        "vm_pu": (float, 1.0), "min_p_mw": (float, 0.0),
        "max_p_mw": (float, 0.0), "min_q_mvar": (float, -9999.0),
        "max_q_mvar": (float, 9999.0), "name": (str, ""),
        "in_service": (bool, True),
    },
    "Load": {
        "id": (int, 0), "node": (str, ""), "p_mw": (float, 0.0),
        "q_mvar": (float, 0.0), "name": (str, ""),
        "in_service": (bool, True),
    },
    "Shunt": {
        "id": (int, 0), "node": (str, ""), "p_mw": (float, 0.0),
        "q_mvar": (float, 0.0), "nom_u_kv": (float, 154.0),
        "sections": (int, 1), "maximum_sections": (int, 1),
        "name": (str, ""), "in_service": (bool, True),
    },
    "Line": {
        "id": (int, 0), "from_node": (str, ""), "to_node": (str, ""),
        "length_km": (float, 1.0), "r_ohm_per_km": (float, 0.0),
        "x_ohm_per_km": (float, 0.1), "c_nf_per_km": (float, 0.0),
        "g_us_per_km": (float, 0.0), "max_i_ka": (float, 1.0),
        "in_service": (bool, True), "name": (str, ""),
    },
    "Transformer": {
        "id": (int, 0), "hv_node": (str, ""), "lv_node": (str, ""),
        "sn_mva": (float, 100.0), "vn_hv_kv": (float, 154.0),
        "vn_lv_kv": (float, 34.5), "vk_percent": (float, 10.0),
        "vkr_percent": (float, 0.0), "pfe_kw": (float, 0.0),
        "i0_percent": (float, 0.0), "shift_degree": (float, 0.0),
        "tap_side": (str, "hv"),
        # kademe alanları float: bazı formatlarda ondalıklı gelebilir
        "tap_pos": (float, 0.0), "tap_neutral": (float, 0.0),
        "min_tap": (float, 0.0), "max_tap": (float, 0.0),
        "tap_step_percent": (float, 0.0), "tap_step_degree": (float, 0.0),
        "tap_changer_type": (str, "ratio"),
        "in_service": (bool, True), "name": (str, ""),
    },
}

# Dosyada ve arayüzde bölümlerin gösterim sırası.
SECTION_ORDER = ["Network", "Node", "ExternalGrid", "Generator", "Load",
                 "Shunt", "Line", "Transformer"]

# Bir baraya (Node.name) referans veren alanlar.
NODE_REF_FIELDS = ("node", "from_node", "to_node", "hv_node", "lv_node")

# Sadece belirli değerleri alabilen alanlar (arayüzde açılır liste olur).
CHOICES: dict[tuple[str, str], list[str]] = {
    ("Node", "bus_type"): ["slack", "pv", "pq"],
    ("Transformer", "tap_side"): ["hv", "lv"],
}

# Yalnızca tek satırı olan bölümler (satır eklenip silinemez).
SINGLE_ROW_SECTIONS = {"Network"}


@dataclass
class Case:
    """Yüklü vakanın tamamı. Arayüzün düzenlediği nesne budur.

    tables    : bölüm adı -> satır listesi (her satır bir dict)
    columns   : bölüm adı -> sütun sırası (kaydederken aynı sıra kullanılır)
    reference : 'Result_*' bölümleri, dosyadaki haliyle (sütun bazlı).
                Kendi sonuçlarımızı doğrulamak için kullanılır.
    modified  : yüklemeden sonra bir değişiklik yapıldı mı?
    """
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    columns: dict[str, list[str]] = field(default_factory=dict)
    reference: dict[str, dict[str, list[Any]]] = field(default_factory=dict)
    source_path: str = ""
    modified: bool = False
    # Son yakınsamış çözüm: bara adı -> (|V| pu, açı rad). Dosyaya yazılmaz;
    # "Flat start" kapalıyken çözücü buradan başlar (warm start).
    last_solution: dict[str, tuple[float, float]] = field(default_factory=dict)
    # Dosyadan okunan ilk hal (değişiklik listesi için; dosyaya yazılmaz).
    original_tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Yük çarpanı: yükler dosyadaki değerin kaç katı? (scale_loads; dosyaya yazılmaz)
    load_scale: float = 1.0

    # --- Network bölümüne kısa yollar ------------------------------------
    @property
    def network(self) -> dict[str, Any]:
        return self.tables["Network"][0]

    @property
    def name(self) -> str:
        return str(self.network.get("name", ""))

    @property
    def base_mva(self) -> float:
        return float(self.network["base_mva"])

    @property
    def f_hz(self) -> float:
        return float(self.network["f_hz"])

    def sections(self) -> list[str]:
        """Bilinen bölümler SECTION_ORDER sırasıyla, sonra bilinmeyenler."""
        known = [s for s in SECTION_ORDER if s in self.tables]
        other = [s for s in self.tables if s not in SECTION_ORDER]
        return known + other

    def node_names(self) -> list[str]:
        return [str(r["name"]) for r in self.tables.get("Node", [])]


class SolverMethod:
    """Arayüzde seçilebilen yöntemlerin adları (SOLVERS sözlüğünün anahtarı)."""
    NEWTON_RAPHSON = "Newton-Raphson (polar, sparse)"


@dataclass
class SolverSettings:
    """Kullanıcının arayüzden ayarladığı çözüm parametreleri."""
    method: str = SolverMethod.NEWTON_RAPHSON
    tolerance: float = DEFAULT_TOLERANCE
    max_iter: int = DEFAULT_MAX_ITER
    flat_start: bool = True            # True: |V|=1, açı=slack açısı; False: son çözümden
    enforce_q_limits: bool = False     # True: Q limitini aşan PV bara PQ'ya çevrilir (tek yönlü)


@dataclass
class BranchFlow:
    """Bir dalın iki ucundaki güç akışı ve kaybı (yakınsamadan sonra)."""
    section: str                       # "Line" ya da "Transformer"
    row: int                           # case.tables[section] içindeki satır indeksi
    name: str
    from_bus: str                      # Line: from_node, Transformer: hv_node
    to_bus: str                        # Line: to_node,   Transformer: lv_node
    p_from_mw: float
    q_from_mvar: float
    p_to_mw: float
    q_to_mvar: float
    p_loss_mw: float
    q_loss_mvar: float
    i_from_ka: float                   # uç akımları [kA]
    i_to_ka: float
    loading_pct: float | None          # yüklenme %; anma değeri yoksa None


@dataclass
class QLimitViolation:
    """Reaktif güç limitini aşan bir generatör barası (yakınsamadan sonra)."""
    bus: str
    q_gen_mvar: float                  # baradaki generatörlerin toplam Q'su
    q_min_mvar: float                  # baradaki generatörlerin toplam Qmin'i
    q_max_mvar: float                  # baradaki generatörlerin toplam Qmax'ı
    side: str                          # "upper" (Q > Qmax) ya da "lower" (Q < Qmin)


@dataclass
class LoadFlowResult:
    """Arayüzün bir çözümden sonra göstereceği her şey."""
    converged: bool
    iterations: int
    mismatch_history: list[float]      # her iterasyondaki max |f| [pu]
    bus_names: list[str]               # iç sıradaki bara isimleri
    vm_pu: np.ndarray                  # |V| (pu)        ZORUNLU ÇIKTI
    va_deg: np.ndarray                 # açı (derece)    ZORUNLU ÇIKTI
    p_inj_mw: np.ndarray               # net enjeksiyon P (üretim - yük)
    q_inj_mvar: np.ndarray             # net enjeksiyon Q (şönt hariç)
    total_p_loss_mw: float             # ZORUNLU ÇIKTI
    total_q_loss_mvar: float           # ZORUNLU ÇIKTI
    branch_flows: list[BranchFlow] = field(default_factory=list)
    bus_types: list[str] = field(default_factory=list)          # "slack"/"pv"/"pq"
    p_load_mw: np.ndarray = field(default_factory=lambda: np.zeros(0))
    q_load_mvar: np.ndarray = field(default_factory=lambda: np.zeros(0))
    p_shunt_mw: np.ndarray = field(default_factory=lambda: np.zeros(0))    # şöntün çektiği
    q_shunt_mvar: np.ndarray = field(default_factory=lambda: np.zeros(0))
    q_violations: list[QLimitViolation] = field(default_factory=list)   # PV kalan ihlaller
    q_switched: dict[str, str] = field(default_factory=dict)   # bara -> "Qmax"/"Qmin" (PV->PQ)
    topology: "Topology | None" = None # enerjisiz baralar, slack seçimi (analyse_topology)
    notes: list[Note] = field(default_factory=list)  # Messages'a yazılacak (tür, metin) notları
    solve_time_s: float = 0.0          # doğrulama + model + çözüm süresi [s] (run_load_flow)
    settings: SolverSettings | None = None   # bu çözümde kullanılan ayarlar (CSV özetine yazılır)
    message: str = ""
    # Tablolarda gösterilen çözüm: "solution" = yakınsamış çözüm; "previous" = Q limitleri
    # uygulanırken son YAKINSAYAN geçiş; "none" = gösterilecek geçerli çözüm yok (tablolar boş).
    shown: str = "solution"
    diagnosis: list[str] = field(default_factory=list)   # yakınsamadıysa: sorunun yeri (diagnose_divergence)

    @property
    def valid(self) -> bool:
        """Sonuç kullanılabilir mi? (yakınsadı)"""
        return self.converged


# Not türleri: arayüz her türü farklı renkte gösterir (Messages sekmesi).
NOTE_DEENERGIZED = "de-energized"   # enerjisiz / devre dışı baralar, karşılanmayan yük, adalar
NOTE_SLACK = "slack"                # slack seçimi, PV'ye çevrilen ExternalGrid
NOTE_QLIMIT = "q-limit"             # PV -> PQ dönüşümleri
NOTE_WARNING = "warning"            # "PV'ye dönebilir", Q limitleriyle yakınsamama
Note = tuple[str, str]              # (tür, metin)


@dataclass
class Topology:
    """Çözümden önce yapılan topoloji analizinin sonucu (analyse_topology).

    Devredeki hat ve trafolar üzerinden bağlantılı bara grupları (adalar)
    bulunur. İçinde ExternalGrid olan her ada çözülür; olmayan adalar
    enerjisiz kabul edilip hesaptan çıkarılır."""
    energized: list[str]               # çözülecek baralar (Node tablosu sırasıyla)
    off: dict[str, str]                # enerjisiz bara -> sebep (arayüzde Status sütunu)
    slack_grids: list[dict[str, Any]]  # her enerjili adanın slack'i olan ExternalGrid satırı
    pv_grids: list[dict[str, Any]]     # PV'ye çevrilen ExternalGrid satırları (P = 0, Q limitsiz)
    islands: int                       # enerjili ada sayısı
    off_load: dict[str, tuple[float, float]] = field(default_factory=dict)  # bara -> kaybedilen (P, Q)
    slack_angle: dict[str, float] = field(default_factory=dict)  # enerjili bara -> adasının slack açısı [°]
    notes: list[Note] = field(default_factory=list)  # kullanıcıya gösterilecek (tür, metin) notları

    @property
    def lost_p_mw(self) -> float:
        return sum(p for p, _q in self.off_load.values())

    @property
    def lost_q_mvar(self) -> float:
        return sum(q for _p, q in self.off_load.values())


# =============================================================================
# MODULE 2 : GİRİŞ / ÇIKIŞ
# =============================================================================

def load_case(path: str | Path) -> Case:
    """JSON vaka dosyasını okuyup Case nesnesine çevirir.

    Hata durumunda anlaşılır bir mesajla ValueError fırlatır; arayüz bu
    mesajı kullanıcıya gösterir.
    """
    path = Path(path)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise ValueError(f"File not found: {path}") from None
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON ({path.name}), line {e.lineno}: {e.msg}") from None

    if not isinstance(raw, dict):
        raise ValueError("The top level of the file must be a JSON object.")

    case = Case(source_path=str(path))
    for section, cols in raw.items():
        if not isinstance(cols, dict):
            raise ValueError(f"Section '{section}' must be a dictionary of columns.")
        if section.startswith(RESULT_PREFIX):
            case.reference[section] = cols          # olduğu gibi sakla
            continue
        case.columns[section] = list(cols.keys())
        case.tables[section] = _columns_to_rows(section, cols)

    for required in ("Network", "Node"):
        if required not in case.tables:
            raise ValueError(f"Required section missing: '{required}'")
    if len(case.tables["Network"]) != 1:
        raise ValueError("The 'Network' section must contain exactly one row.")

    # Dosyada hiç olmayan bilinen bölümleri boş tablo olarak ekle
    # (ör. şöntü olmayan bir vaka). Böylece arayüz sekmesi yine görünür.
    for section in SECTION_ORDER:
        if section not in case.tables:
            case.tables[section] = []
            case.columns[section] = list(SCHEMA[section])

    _apply_schema(case)
    case.original_tables = copy.deepcopy(case.tables)
    return case


def _columns_to_rows(section: str, cols: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """{'a': [1, 2], 'b': [3, 4]}  ->  [{'a': 1, 'b': 3}, {'a': 2, 'b': 4}]"""
    lengths = {name: len(values) for name, values in cols.items()}
    if len(set(lengths.values())) > 1:
        raise ValueError(f"Columns of section '{section}' have different lengths: {lengths}")
    n_rows = next(iter(lengths.values()), 0)
    return [{name: cols[name][i] for name in cols} for i in range(n_rows)]


def _rows_to_columns(rows: list[dict[str, Any]], columns: list[str]) -> dict[str, list[Any]]:
    """_columns_to_rows'un tersi (kaydederken kullanılır)."""
    return {name: [row.get(name) for row in rows] for name in columns}


def _apply_schema(case: Case) -> None:
    """Bilinen bölümlerde eksik sütunları varsayılanla tamamlar ve
    değerleri şemadaki tipe çevirir (ör. JSON'daki 1 -> 1.0 float)."""
    for section, rows in case.tables.items():
        schema = SCHEMA.get(section)
        if schema is None:
            continue                                # bilinmeyen bölüm: dokunma
        for name, (_typ, default) in schema.items():
            if name not in case.columns[section]:
                case.columns[section].append(name)
                for row in rows:
                    row[name] = default
        for i, row in enumerate(rows):
            for name, (typ, _default) in schema.items():
                try:
                    row[name] = convert_value(row[name], typ)
                except ValueError as e:
                    raise ValueError(f"{section} row {i}, '{name}': {e}") from None


def convert_value(value: Any, typ: type) -> Any:
    """Bir değeri (JSON'dan ya da arayüzdeki metin kutusundan) istenen
    tipe çevirir. Çevrilemezse ValueError fırlatır."""
    if typ is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("true", "1", "evet", "yes"):
            return True
        if text in ("false", "0", "hayır", "hayir", "no"):
            return False
        raise ValueError(f"'{value}' must be True/False")
    if typ in (int, float):
        try:
            number = float(str(value).replace(",", "."))   # "3,5" de kabul
        except ValueError:
            raise ValueError(f"'{value}' must be a number") from None
    if typ is int:
        if not number.is_integer():                 # "3", 3.0 kabul edilir
            raise ValueError(f"'{value}' must be an integer")
        return int(number)
    if typ is float:
        if not math.isfinite(number):
            raise ValueError(f"'{value}' must be a finite number")
        return number
    return str(value)


def column_type(case: Case, section: str, column: str) -> type:
    """Bir sütunun tipi: şemada varsa oradan, yoksa mevcut değerlerden."""
    schema = SCHEMA.get(section, {})
    if column in schema:
        return schema[column][0]
    values = [row.get(column) for row in case.tables.get(section, [])]
    if values and all(isinstance(v, bool) for v in values):
        return bool
    if values and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return float
    return str


def case_to_dict(case: Case, include_reference: bool) -> dict[str, Any]:
    """Case'i dosyadakiyle aynı (sütun bazlı) yapıya çevirir."""
    out: dict[str, Any] = {}
    for section in case.sections():
        out[section] = _rows_to_columns(case.tables[section], case.columns[section])
    if include_reference:
        out.update(case.reference)
    return out


def write_case_json(case: Case, path: str | Path) -> None:
    """Vakayı aynı JSON formatında yazar; Case nesnesini değiştirmez. Referans
    sonuçlar (Result_*) hâlâ geçerliyse onlar da yazılır (bkz. mark_modified)."""
    data = case_to_dict(case, include_reference=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def save_case(case: Case, path: str | Path) -> None:
    """Vakayı kaydeder ve artık bu dosyaya bağlar (File -> Save / Save as)."""
    write_case_json(case, path)
    case.source_path = str(path)
    case.modified = False


def mark_modified(case: Case) -> bool:
    """Vakada değişiklik yapıldığını işaretler. Dosyadaki referans sonuçlar
    (Result_*) artık bu şebekeye ait olmadığı için silinir; yanlışlıkla
    eski sonuçla karşılaştırma yapılmasın. Referans silindiyse True döner."""
    case.modified = True
    had_reference = bool(case.reference)
    case.reference.clear()
    return had_reference


def empty_case() -> Case:
    """'Yeni vaka' için: tek satırlık Network ve boş eleman tabloları."""
    case = Case()
    for section in SECTION_ORDER:
        case.columns[section] = list(SCHEMA[section])
        case.tables[section] = []
    case.tables["Network"] = [{k: d for k, (_t, d) in SCHEMA["Network"].items()}]
    return case


def new_row(case: Case, section: str) -> dict[str, Any]:
    """Arayüzdeki 'Ekle' için varsayılan değerlerle yeni bir satır üretir.
    id = en büyük id + 1, isim = mevcut isim kalıbına göre (ör. 'Bus 15')."""
    rows = case.tables[section]
    row: dict[str, Any] = {}
    for column in case.columns[section]:
        if column in SCHEMA.get(section, {}):
            row[column] = SCHEMA[section][column][1]
        else:                                       # bilinmeyen alan
            typ = column_type(case, section, column)
            row[column] = True if typ is bool else 0.0 if typ is float else ""
    if "id" in row:
        row["id"] = max((int(r["id"]) for r in rows), default=-1) + 1
    if "name" in row:
        row["name"] = _next_name(rows, section)
    nodes = case.node_names()
    for ref in NODE_REF_FIELDS:                     # baraya varsayılan bağlantı
        if ref in row and nodes:
            row[ref] = nodes[0]
    if section == "Line" and len(nodes) > 1:
        row["to_node"] = nodes[1]
    if section == "Transformer" and len(nodes) > 1:
        row["lv_node"] = nodes[1]
    # Anma gerilimi = bağlandığı baranın base_kv'si (sabit 154 kV değil!). v7'de 154 kV
    # kaldığı için 0.208 kV baraya eklenen kondansatörün etkisi (0.208/154)^2 kat küçülüyordu.
    for ref, kv_field in RATED_KV_FIELDS.get(section, {}).items():
        kv = node_base_kv(case, str(row.get(ref, "")))
        if kv is not None:
            row[kv_field] = kv
    return row


# Bağlandığı baranın gerilimiyle aynı seviyede olması gereken anma gerilimi alanları:
# bölüm -> {bara alanı: anma gerilimi alanı}
RATED_KV_FIELDS: dict[str, dict[str, str]] = {
    "Shunt": {"node": "nom_u_kv"},
    "Transformer": {"hv_node": "vn_hv_kv", "lv_node": "vn_lv_kv"},
}


def node_base_kv(case: Case, name: str) -> float | None:
    """Baranın base_kv değeri; bara yoksa None."""
    for r in case.tables.get("Node", []):
        if r["name"] == name:
            return float(r["base_kv"])
    return None


def scale_loads(case: Case, factor: float) -> int:
    """Bütün yükleri (P ve Q, güç faktörü sabit) DOSYADAKİ değerlerin factor
    katına getirir. Çarpan birikmez: 1.2'den sonra 1.3 yazılırsa yükler ilk
    halin 1.3 katı olur (o anki değer 1.3/1.2 ile çarpılır); 1.0 ilk hale döner.
    P < 0 olan "yükler" aslında üretimdir (ör. IEEE-300'de 8 adet), büyütülmez.
    Değişen yük sayısını döndürür."""
    if not (math.isfinite(factor) and factor > 0):
        raise ValueError("The load multiplier must be a positive number.")
    ratio = factor / case.load_scale
    count = 0
    for r in case.tables.get("Load", []):
        if r["p_mw"] < 0:
            continue
        for key in ("p_mw", "q_mvar"):
            r[key] = float(f"{r[key] * ratio:.12g}")   # 21.700000000000003 -> 21.7
        count += 1
    case.load_scale = factor
    return count


def _next_name(rows: list[dict[str, Any]], section: str) -> str:
    """'Bus 1'...'Bus 14' varsa 'Bus 15' döndürür."""
    prefixes: Counter[str] = Counter()
    max_number = 0
    for r in rows:
        m = re.match(r"^(.*?)(\d+)$", str(r.get("name", "")))
        if m:
            prefixes[m.group(1)] += 1
            max_number = max(max_number, int(m.group(2)))
    prefix = prefixes.most_common(1)[0][0] if prefixes else f"{section} "
    return f"{prefix}{max_number + 1}"


def connected_elements(case: Case, node_name: str) -> list[tuple[str, int]]:
    """Bir baraya bağlı tüm elemanlar: [(bölüm, satır indeksi), ...]"""
    found = []
    for section in case.sections():
        if section == "Node":
            continue
        for i, row in enumerate(case.tables[section]):
            if any(row.get(ref) == node_name for ref in NODE_REF_FIELDS):
                found.append((section, i))
    return found


def rename_node(case: Case, old: str, new: str) -> int:
    """Bara adı değişince ona bağlı elemanlardaki referansları da günceller.
    (Elemanlar baraya isimle bağlı olduğu için bu şart.) Güncellenen
    referans sayısını döndürür."""
    count = 0
    for section in case.sections():
        if section == "Node":
            continue
        for row in case.tables[section]:
            for ref in NODE_REF_FIELDS:
                if row.get(ref) == old:
                    row[ref] = new
                    count += 1
    return count


def delete_node(case: Case, index: int, cascade: bool) -> None:
    """Barayı siler. cascade=True ise bağlı elemanları da siler; False ise
    bağlı eleman varken silmeyi reddeder (askıda referans kalmasın)."""
    name = case.tables["Node"][index]["name"]
    attached = connected_elements(case, name)
    if attached and not cascade:
        raise ValueError(f"{len(attached)} element(s) are connected to bus '{name}'.")
    # Aynı bölümden birden fazla satır silinecekse indeksler kaymasın diye
    # büyükten küçüğe sil.
    for section, i in sorted(attached, key=lambda t: t[1], reverse=True):
        del case.tables[section][i]
    del case.tables["Node"][index]


def case_summary(case: Case) -> str:
    """Kısa metin özeti (komut satırı ve arayüz durum çubuğu için)."""
    counts = ", ".join(f"{s}: {len(case.tables[s])}" for s in case.sections()
                       if s != "Network")
    return (f"{case.name}  |  Sbase = {case.base_mva:g} MVA, f = {case.f_hz:g} Hz"
            f"  |  {counts}")


# =============================================================================
# MODULE 3 : DOĞRULAMA VE BARA İNDEKSLEME
# =============================================================================

def in_service(row: dict[str, Any]) -> bool:
    return bool(row.get("in_service", True))


def validate_case(case: Case) -> tuple[list[str], list[str]]:
    """Çözmeden önce vakayı kontrol eder. (hatalar, uyarılar) döndürür.
    Hata varsa çözüm yapılmamalı; uyarılar bilgi amaçlıdır."""
    errors: list[str] = []
    warnings: list[str] = []

    if not case.tables["Node"]:
        errors.append("The case is empty - open a case first (File → Open).")
        return errors, warnings

    # --- programın tanımadığı bölümler -------------------------------------
    # Okunur ve arayüzde gösterilir ama hesaba katılmaz (ör. üç sargılı trafo).
    for section in case.sections():
        if section not in SCHEMA and case.tables[section]:
            warnings.append(f"Section '{section}' is not supported by this program; "
                            f"its {len(case.tables[section])} row(s) are IGNORED in the calculation.")

    # --- sistem büyüklükleri ---------------------------------------------
    if case.base_mva <= 0:
        errors.append("Network.base_mva must be positive.")
    if case.f_hz <= 0:
        errors.append("Network.f_hz must be positive.")

    # --- baralar -----------------------------------------------------------
    nodes = case.tables["Node"]
    names = [r["name"] for r in nodes]
    for name, n in Counter(names).items():
        if n > 1:
            errors.append(f"Duplicate bus name: '{name}' ({n} times)")
    for r in nodes:
        if r["base_kv"] <= 0:
            errors.append(f"{r['name']}: base_kv must be positive.")
    active_nodes = {r["name"] for r in nodes if in_service(r)}
    all_nodes = set(names)

    # --- referanslar -----------------------------------------------------
    for section in case.sections():
        if section in ("Network", "Node"):
            continue
        for row in case.tables[section]:
            label = f"{section} '{row.get('name', row.get('id'))}'"
            for ref in NODE_REF_FIELDS:
                if ref not in row:
                    continue
                if row[ref] not in all_nodes:
                    errors.append(f"{label}: bus '{row[ref]}' does not exist ({ref}).")
                elif in_service(row) and row[ref] not in active_nodes:
                    warnings.append(f"{label}: its bus is out of service; "
                                    "the element will be ignored.")

    # --- slack (ExternalGrid) ------------------------------------------
    grids = [r for r in case.tables.get("ExternalGrid", [])
             if in_service(r) and r["node"] in active_nodes]
    if not grids:
        errors.append("No in-service ExternalGrid (slack bus).")
    # Birden fazla ExternalGrid artık hata değil: analyse_topology her adada
    # bir slack seçer, diğerlerini PV'ye çevirir (aşağıda uyarı olarak yazılır).

    # --- generatörler ----------------------------------------------------
    gens = [r for r in case.tables.get("Generator", [])
            if in_service(r) and r["node"] in active_nodes]
    vset: dict[str, set[float]] = {}
    for g in gens:
        vset.setdefault(g["node"], set()).add(g["vm_pu"])
        if g["vm_pu"] <= 0:
            errors.append(f"Generator '{g['name']}': vm_pu must be positive.")
    for node, values in vset.items():
        if len(values) > 1:
            errors.append(f"{node}: generators on the same bus have different "
                          f"vm_pu set-points {sorted(values)}.")
    grid_nodes = {g["node"] for g in grids}
    for g in gens:
        if g["node"] in grid_nodes:
            warnings.append(f"Generator '{g['name']}' is on an ExternalGrid bus; its P is "
                            "included, the voltage is set by the ExternalGrid.")

    # --- Node.bus_type ile elemanların tutarlılığı -----------------------
    # Bara tipini ELEMANLARDAN türetiyoruz (ExternalGrid -> slack,
    # Generator -> pv, diğerleri -> pq). Dosyadaki bus_type farklıysa uyar.
    derived = derive_bus_types(case)
    for r in nodes:
        if in_service(r) and r["bus_type"] != derived.get(r["name"], "pq"):
            warnings.append(f"{r['name']}: bus_type='{r['bus_type']}' but the connected "
                            f"elements imply '{derived.get(r['name'], 'pq')}'. "
                            "The element-based type will be used.")

    # --- dallar ----------------------------------------------------------
    for r in case.tables.get("Line", []):
        if not in_service(r):
            continue
        if r["length_km"] <= 0:
            errors.append(f"Line '{r['name']}': length_km must be positive.")
        if r["r_ohm_per_km"] == 0 and r["x_ohm_per_km"] == 0:
            errors.append(f"Line '{r['name']}': r = x = 0 (zero impedance).")
        if r["from_node"] == r["to_node"]:
            errors.append(f"Line '{r['name']}': both ends are on the same bus.")
    for r in case.tables.get("Transformer", []):
        if not in_service(r):
            continue
        label = f"Transformer '{r['name']}'"
        if r["sn_mva"] <= 0 or r["vn_hv_kv"] <= 0 or r["vn_lv_kv"] <= 0:
            errors.append(f"{label}: sn_mva, vn_hv_kv and vn_lv_kv must be positive.")
        if r["vk_percent"] <= 0:
            errors.append(f"{label}: vk_percent must be positive.")
        if r["vkr_percent"] > r["vk_percent"]:
            errors.append(f"{label}: vkr_percent cannot exceed vk_percent.")
        if r["tap_side"] not in ("hv", "lv"):
            errors.append(f"{label}: tap_side must be 'hv' or 'lv'.")
        if r["hv_node"] == r["lv_node"]:
            errors.append(f"{label}: both ends are on the same bus.")
        if str(r.get("tap_changer_type", "ratio")).lower() != "ratio" and r["tap_pos"] != r["tap_neutral"]:
            warnings.append(f"{label}: tap_changer_type '{r['tap_changer_type']}' is "
                            "not supported; the tap is modelled as 'ratio'.")

    for r in case.tables.get("Shunt", []):
        if in_service(r) and r["nom_u_kv"] <= 0:
            errors.append(f"Shunt '{r['name']}': nom_u_kv must be positive.")

    # --- anma gerilimi, bağlı baranın gerilim seviyesinden çok farklı mı? -----
    # Örnek: 0.208 kV baradaki şöntte nom_u_kv = 154 kalırsa şönt etkisiz olur.
    base_kv = {r["name"]: r["base_kv"] for r in nodes}
    for section, fields in RATED_KV_FIELDS.items():
        for r in case.tables.get(section, []):
            for ref, kv_field in fields.items():
                kv = base_kv.get(r[ref], 0)
                if in_service(r) and kv > 0 and r[kv_field] > 0 and abs(r[kv_field] / kv - 1) > 0.2:
                    warnings.append(f"{section} '{r['name']}': {kv_field} = {r[kv_field]:g} kV but "
                                    f"{r[ref]} is {kv:g} kV. Check the data.")

    # --- bağlantılılık ve slack seçimi -----------------------------------
    # Slack'e bağlı olmayan baralar artık hata değil: enerjisiz kabul edilir.
    # Topoloji notları (enerjisiz baralar, slack seçimi) uyarı olarak eklenir.
    if grids and not errors:
        warnings.extend(text for _kind, text in analyse_topology(case).notes)

    return errors, warnings


def derive_bus_types(case: Case) -> dict[str, str]:
    """Bara adı -> 'slack' / 'pv' / 'pq' (devredeki elemanlara göre)."""
    types: dict[str, str] = {}
    for g in case.tables.get("Generator", []):
        if in_service(g):
            types[g["node"]] = "pv"
    for e in case.tables.get("ExternalGrid", []):
        if in_service(e):
            types[e["node"]] = "slack"             # slack, pv'yi ezer
    return types


def find_islands(case: Case) -> list[list[str]]:
    """Devredeki baraları, devredeki hat ve trafolar üzerinden bağlantılı
    gruplara (adalara) ayırır. Genişlik öncelikli arama (BFS): henüz
    ziyaret edilmemiş bir baradan başlayıp komşuları dolaşır; ulaşılan her
    bara aynı adadadır. Her ada Node tablosu sırasıyla döner."""
    active = [r["name"] for r in case.tables["Node"] if in_service(r)]
    neighbours: dict[str, list[str]] = {n: [] for n in active}
    for section, a, b in (("Line", "from_node", "to_node"),
                          ("Transformer", "hv_node", "lv_node")):
        for r in case.tables.get(section, []):
            if in_service(r) and r[a] in neighbours and r[b] in neighbours:
                neighbours[r[a]].append(r[b])
                neighbours[r[b]].append(r[a])
    order = {n: k for k, n in enumerate(active)}
    seen: set[str] = set()
    islands = []
    for start in active:
        if start in seen:
            continue
        seen.add(start)
        group = [start]
        queue = deque([start])
        while queue:
            for nxt in neighbours[queue.popleft()]:
                if nxt not in seen:
                    seen.add(nxt)
                    group.append(nxt)
                    queue.append(nxt)
        islands.append(sorted(group, key=order.__getitem__))
    return islands


def _name_list(names: list[str], limit: int = 15) -> str:
    """Uzun isim listelerini mesajlarda kısaltır."""
    return ", ".join(names[:limit]) + (f" ... (+{len(names) - limit})" if len(names) > limit else "")


def analyse_topology(case: Case) -> Topology:
    """Topoloji işleme: hangi baralar çözülecek, slack(lar) hangisi?

    1) Devre dışı baralar (Node.in_service = False) enerjisizdir.
    2) Devredeki baralar adalara ayrılır (find_islands).
    3) İçinde devrede ExternalGrid OLMAYAN ada enerjisizdir: baraları ve
       bağlı yük/generatör/şöntler hesaptan çıkar (kaynağı olmayan bölge
       söner). Bu baralardaki yükler "kaybedilen yük" olarak raporlanır.
    4) ExternalGrid olan her adada bir slack seçilir: max_p_mw değeri en
       büyük olan (eşitlikte tablodaki ilk). Aynı adadaki diğer
       ExternalGrid'ler PV baraya çevrilir: P = 0, |V| = vm_pu, Q limiti yok.
       Farklı adalardaki ExternalGrid'lerin her biri kendi adasının slack'idir.
    Vakanın validate_case'in diğer kontrollerinden geçtiği varsayılır.
    """
    nodes = case.tables["Node"]
    off: dict[str, str] = {r["name"]: "Out of service" for r in nodes if not in_service(r)}
    grids = [g for g in case.tables.get("ExternalGrid", []) if in_service(g)]
    gens = [g for g in case.tables.get("Generator", []) if in_service(g)]
    notes: list[Note] = []
    slack_grids: list[dict[str, Any]] = []
    pv_grids: list[dict[str, Any]] = []
    energized_set: set[str] = set()
    islands = 0
    isolated: list[str] = []
    lost_gens: list[str] = []
    slack_angle: dict[str, float] = {}

    for island in find_islands(case):
        members = set(island)
        in_island = [g for g in grids if g["node"] in members]
        if not in_island:
            for name in island:
                off[name] = "De-energized (isolated)"
            isolated += island
            lost_gens += [str(g["name"]) for g in gens if g["node"] in members]
            continue
        islands += 1
        energized_set |= members
        # en büyük max_p_mw; eşitlikte tablodaki ilk (sorted kararlıdır)
        ranked = sorted(in_island, key=lambda g: -g["max_p_mw"])
        slack = ranked[0]
        slack_grids.append(slack)
        for name in island:                     # flat start bu adanın slack açısıyla
            slack_angle[name] = slack["va_degree"]
        others = [g for g in ranked[1:] if g["node"] != slack["node"]]
        pv_grids += others
        if others:
            notes.append((NOTE_SLACK,
                f"ExternalGrid '{slack['name']}' ({slack['node']}) is the slack bus of its "
                f"island (largest max_p_mw); converted to PV (P = 0, no Q limit): "
                + ", ".join(f"'{g['name']}' ({g['node']})" for g in others) + "."))
        same_bus = [g for g in ranked[1:] if g["node"] == slack["node"]]
        if same_bus:
            notes.append((NOTE_SLACK, f"{slack['node']}: more than one ExternalGrid on the "
                          f"slack bus; only '{slack['name']}' is used."))

    off_load: dict[str, tuple[float, float]] = {}
    for ld in case.tables.get("Load", []):
        if in_service(ld) and ld["node"] in off:
            p, q = off_load.get(ld["node"], (0.0, 0.0))
            off_load[ld["node"]] = (p + ld["p_mw"], q + ld["q_mvar"])

    out = [r["name"] for r in nodes if not in_service(r)]
    if out:
        notes.append((NOTE_DEENERGIZED, f"{len(out)} bus(es) are out of service: {_name_list(out)}."))
    if isolated:
        text = (f"{len(isolated)} bus(es) are not connected to any ExternalGrid and are "
                f"DE-ENERGIZED (removed from the calculation): {_name_list(isolated)}.")
        if lost_gens:
            text += f" Generators lost with them: {_name_list(lost_gens)}."
        notes.append((NOTE_DEENERGIZED, text))
    if off_load:
        notes.append((NOTE_DEENERGIZED,
                      f"Load not supplied (on de-energized / out-of-service buses): "
                      f"P = {sum(p for p, _ in off_load.values()):.3f} MW, "
                      f"Q = {sum(q for _, q in off_load.values()):.3f} MVAr."))
    if islands > 1:
        notes.append((NOTE_DEENERGIZED, f"The network is split into {islands} energized "
                      "islands; each is solved with its own slack bus."))

    energized = [r["name"] for r in nodes if r["name"] in energized_set]
    return Topology(energized=energized, off=off, slack_grids=slack_grids, pv_grids=pv_grids,
                    islands=islands, off_load=off_load, slack_angle=slack_angle,
                    notes=notes)


# =============================================================================
# MODULE 4 : ŞEBEKE MATRİSLERİ
# =============================================================================

#
# Bütün değerler SİSTEM tabanında per-unit'tir:
#   S_base = Network.base_mva,   Z_base = (bara base_kv)^2 / S_base  [ohm]
#
# Her dal (hat ya da trafo) iki uçlu bir eleman olarak 2x2 admitans
# matrisiyle temsil edilir ("stamp"):
#     [I_f]   [Y_ff  Y_ft] [V_f]
#     [I_t] = [Y_tf  Y_tt] [V_t]
# build_ybus bu 4 değeri Y-bus'ın (f,f), (f,t), (t,f), (t,t) elemanlarına ekler.

@dataclass
class Branch:
    """Bir dalın pu modeli. f = from/hv ucu, t = to/lv ucu (iç indeks)."""
    section: str        # "Line" ya da "Transformer"
    row: int            # case.tables[section] içindeki satır indeksi
    name: str
    f: int
    t: int
    yff: complex
    yft: complex
    ytf: complex
    ytt: complex
    kv_f: float = 0.0       # uçlardaki bara base_kv (akım hesabı için)
    kv_t: float = 0.0
    i_max_ka: float = 0.0   # hat akım sınırı (paralel hatlar dahil); 0 = yok
    sn_mva: float = 0.0     # trafo anma gücü; 0 = yok


@dataclass
class NetworkModel:
    """Çözücünün kullandığı pu modeli (yalnız devredeki elemanlar)."""
    bus_names: list[str]            # iç sıradaki bara isimleri
    index: dict[str, int]           # bara adı -> iç indeks
    base_mva: float
    slack: np.ndarray               # slack bara indeksleri (her enerjili adada bir tane)
    pv: np.ndarray                  # PV bara indeksleri (sıralı)
    pq: np.ndarray                  # PQ bara indeksleri (sıralı)
    vm_set: np.ndarray              # slack ve PV için |V| ayar değeri, diğerleri 1.0
    va_set: np.ndarray              # slack: sabit açı; diğerleri: adasının slack açısı (flat start) [rad]
    p_sch: np.ndarray               # planlanan net P enjeksiyonu (üretim - yük) [pu]
    q_sch: np.ndarray               # planlanan net Q enjeksiyonu (yalnız PQ için anlamlı) [pu]
    p_load: np.ndarray              # bara yük P'si [pu]
    q_load: np.ndarray              # bara yük Q'su [pu] (Q limiti için, Adım 6)
    q_min: np.ndarray               # baradaki generatörlerin toplam Qmin [pu]
    q_max: np.ndarray               # baradaki generatörlerin toplam Qmax [pu]
    y_shunt: np.ndarray             # bara şönt admitansları [pu]
    branches: list[Branch]
    topology: Topology              # enerjisiz baralar, slack seçimi


def line_model(row: dict[str, Any], base_kv: float, s_base: float, f_hz: float
               ) -> tuple[complex, complex, complex, complex]:
    """Hat: nominal pi modeli.

        z   = (r + jx) * uzunluk / Z_base                (seri empedans, pu)
        y_sh = (g + j*2*pi*f*C) * uzunluk * Z_base       (TOPLAM şönt admitans, pu)
        Y_ff = Y_tt = 1/z + y_sh/2,   Y_ft = Y_tf = -1/z
    Birimler: r, x [ohm/km], C [nF/km], g [uS/km]. Z_base from barasından.
    "parallel" alanı varsa (paralel hat sayısı) dikkate alınır.
    """
    z_base = base_kv ** 2 / s_base
    length = row["length_km"]
    parallel = float(row.get("parallel", 1) or 1)
    z = complex(row["r_ohm_per_km"], row["x_ohm_per_km"]) * length / z_base / parallel
    g = row["g_us_per_km"] * 1e-6                               # S/km
    b = 2 * math.pi * f_hz * row["c_nf_per_km"] * 1e-9          # S/km
    y_sh = complex(g, b) * length * z_base * parallel
    ys = 1 / z
    return ys + y_sh / 2, -ys, -ys, ys + y_sh / 2


def transformer_tap(row: dict[str, Any]) -> tuple[float, float, float]:
    """Kademe konumunu hesaba katarak trafonun (vn_hv, vn_lv, faz açısı [°])
    değerlerini döndürür.

    Kademe gerilimi: du = vn * tap_step_percent/100 * (tap_pos - tap_neutral)
    Bu gerilim vektörü, kademenin olduğu sargının nominal gerilimine
    tap_step_degree açısıyla eklenir (açı 0 ise sadece genlik değişir):
        vn_yeni = |vn + du * e^(j*tap_step_degree)|
    Kademe açısı varsa trafonun faz kaydırmasına eklenir (lv tarafında ters işaret).
    """
    vn_hv, vn_lv = row["vn_hv_kv"], row["vn_lv_kv"]
    shift = row["shift_degree"]
    steps = row["tap_pos"] - row["tap_neutral"]
    if steps != 0 and (row["tap_step_percent"] != 0 or row["tap_step_degree"] != 0):
        on_hv = row["tap_side"] == "hv"
        vn = vn_hv if on_hv else vn_lv
        du = vn * row["tap_step_percent"] / 100 * steps
        tapped = vn + du * complex(math.cos(math.radians(row["tap_step_degree"])),
                                   math.sin(math.radians(row["tap_step_degree"])))
        angle = math.degrees(math.atan2(tapped.imag, tapped.real))
        if on_hv:
            vn_hv, shift = abs(tapped), shift + angle
        else:
            vn_lv, shift = abs(tapped), shift - angle
    return vn_hv, vn_lv, shift


def transformer_model(row: dict[str, Any], kv_hv: float, kv_lv: float, s_base: float
                      ) -> tuple[complex, complex, complex, complex]:
    """İki sargılı trafo. f = hv ucu, t = lv ucu.

    1) Kademe: vn_hv, vn_lv ve faz kaydırma transformer_tap ile bulunur.
       Karmaşık dönüştürme oranı (ideal trafo, hv tarafında):
           t = (vn_hv/vn_lv) / (kv_hv/kv_lv) * e^(j*shift)
       (Trafonun nominal oranı bara gerilim oranına eşitse ve kademe yoksa t = 1.)
    2) Kısa devre empedansı (vk %, vkr %) trafo tabanından sistem tabanına,
       lv tarafına indirgenerek çevrilir:
           ölçek = S_base/sn * (vn_lv/kv_lv)^2
           |z| = vk/100 * ölçek,  r = vkr/100 * ölçek,  x = sqrt(|z|^2 - r^2)
    3) Mıknatıslanma kolu (pfe kW, i0 %), lv tarafında, pu:
           g = pfe/1000 / sn * ölçek_y,  |y| = |i0|/100 * ölçek_y
           y_m = g - j*sqrt(|y|^2 - g^2)          (endüktif)
       NOT: Bazı örnek dosyalarda i0 negatif; referans çözümler işareti
       yok sayıp |i0| kullanıyor (5 vakada doğrulandı), biz de öyle yapıyoruz.
    4) T modeli: seri empedans ikiye bölünür (z/2 - y_m - z/2). Y-bus'a
       koyabilmek için Y-Δ dönüşümüyle eşdeğer pi'ye çevrilir:
           za = zb = z/2,  zc = 1/y_m,  S = za*zb + za*zc + zb*zc
           z_seri = S/zc,  y_hv = zb/S,  y_lv = za/S   (pi'nin uç şöntleri)
       y_m = 0 ise doğrudan seri empedans kalır.
    5) İdeal trafo hv tarafında olduğu için:
           Y_ff = (ys + y_hv)/|t|^2,  Y_ft = -ys/conj(t),
           Y_tf = -ys/t,              Y_tt =  ys + y_lv
    """
    vn_hv, vn_lv, shift = transformer_tap(row)
    ratio = (vn_hv / vn_lv) / (kv_hv / kv_lv)
    tap = ratio * complex(math.cos(math.radians(shift)), math.sin(math.radians(shift)))

    sn = row["sn_mva"]
    scale_z = s_base / sn * (vn_lv / kv_lv) ** 2
    z_abs = row["vk_percent"] / 100 * scale_z
    r = row["vkr_percent"] / 100 * scale_z
    z = complex(r, math.sqrt(max(z_abs ** 2 - r ** 2, 0.0)))

    # Mıknatıslanma: y [pu] = Y[S] * Z_base(lv) ; Y[S] = S[MVA] / vn_lv[kV]^2
    scale_y = kv_lv ** 2 / s_base / row["vn_lv_kv"] ** 2
    g = row["pfe_kw"] / 1000 * scale_y
    y_abs = abs(row["i0_percent"]) / 100 * sn * scale_y
    y_m = complex(g, -math.sqrt(max(y_abs ** 2 - g ** 2, 0.0)))

    if y_m == 0:
        ys, y_hv, y_lv = 1 / z, 0j, 0j
    else:
        za = zb = z / 2
        zc = 1 / y_m
        s = za * zb + za * zc + zb * zc
        ys, y_hv, y_lv = zc / s, zb / s, za / s

    return ((ys + y_hv) / abs(tap) ** 2, -ys / tap.conjugate(), -ys / tap, ys + y_lv)


def shunt_admittance(row: dict[str, Any], base_kv: float, s_base: float) -> complex:
    """Bara şöntü. Dosyadaki p_mw, q_mvar: nom_u_kv geriliminde ÇEKİLEN güç
    (q_mvar < 0 -> kapasitif, güç verir). Admitans pu:
        y = (p - jq) * sections / S_base * (base_kv / nom_u_kv)^2
    (S = V^2 * conj(Y)  =>  Y = conj(S) / V^2)
    """
    p, q = row["p_mw"], row["q_mvar"]
    return complex(p, -q) * row["sections"] / s_base * (base_kv / row["nom_u_kv"]) ** 2


def build_model(case: Case) -> NetworkModel:
    """Ham tabloları pu modeline çevirir. Yalnızca ENERJİLİ baralar modele
    girer (analyse_topology); devre dışı elemanlar ve enerjisiz/devre dışı
    baraya bağlı elemanlar atlanır. Vakanın validate_case'ten hatasız
    geçtiği varsayılır (run_load_flow bunu garanti eder)."""
    s_base, f_hz = case.base_mva, case.f_hz
    topo = analyse_topology(case)
    index = {name: i for i, name in enumerate(topo.energized)}
    n = len(index)
    kv = {r["name"]: r["base_kv"] for r in case.tables["Node"]}

    def active(row: dict[str, Any], *refs: str) -> bool:
        """Eleman devrede mi ve bütün uçları devredeki baralara mı bağlı?"""
        return in_service(row) and all(row[ref] in index for ref in refs)

    # --- bara tipleri ve ayar değerleri ---------------------------------
    vm_set = np.ones(n)
    p_sch = np.zeros(n)
    q_sch = np.zeros(n)
    p_load = np.zeros(n)
    q_load = np.zeros(n)
    q_min = np.full(n, -np.inf)
    q_max = np.full(n, np.inf)
    is_pv = np.zeros(n, dtype=bool)

    for g in case.tables.get("Generator", []):
        if active(g, "node"):
            i = index[g["node"]]
            p_sch[i] += g["p_mw"] / s_base
            vm_set[i] = g["vm_pu"]
            if not is_pv[i]:                    # bu baradaki ilk generatör
                q_min[i], q_max[i] = 0.0, 0.0
                is_pv[i] = True
            q_min[i] += g["min_q_mvar"] / s_base   # birden fazla generatör: limitler toplanır
            q_max[i] += g["max_q_mvar"] / s_base

    for ld in case.tables.get("Load", []):
        if active(ld, "node"):
            i = index[ld["node"]]
            p_sch[i] -= ld["p_mw"] / s_base
            q_sch[i] -= ld["q_mvar"] / s_base
            p_load[i] += ld["p_mw"] / s_base
            q_load[i] += ld["q_mvar"] / s_base

    # PV'ye çevrilen ExternalGrid'ler: P = 0 (p_sch'e bir şey eklenmez),
    # |V| = vm_pu, Q limiti yok (aynı baradaki generatörün limiti de kalkar).
    for e in topo.pv_grids:
        i = index[e["node"]]
        vm_set[i] = e["vm_pu"]
        is_pv[i] = True
        q_min[i], q_max[i] = -np.inf, np.inf

    if not topo.slack_grids:
        raise ValueError("No in-service ExternalGrid (slack bus).")
    slack = np.array([index[e["node"]] for e in topo.slack_grids], dtype=int)
    va_set = np.radians([topo.slack_angle[name] for name in topo.energized])
    for e in topo.slack_grids:
        i = index[e["node"]]
        vm_set[i] = e["vm_pu"]
        is_pv[i] = False                        # slack, PV'den önceliklidir

    pv = np.flatnonzero(is_pv)
    is_slack = np.zeros(n, dtype=bool)
    is_slack[slack] = True
    pq = np.flatnonzero(~is_slack & ~is_pv)

    # --- şöntler ---------------------------------------------------------
    y_shunt = np.zeros(n, dtype=complex)
    for sh in case.tables.get("Shunt", []):
        if active(sh, "node"):
            y_shunt[index[sh["node"]]] += shunt_admittance(sh, kv[sh["node"]], s_base)

    # --- dallar ----------------------------------------------------------
    branches: list[Branch] = []
    for k, ln in enumerate(case.tables.get("Line", [])):
        if active(ln, "from_node", "to_node"):
            stamp = line_model(ln, kv[ln["from_node"]], s_base, f_hz)
            branches.append(Branch("Line", k, str(ln["name"]), index[ln["from_node"]],
                                   index[ln["to_node"]], *stamp,
                                   kv_f=kv[ln["from_node"]], kv_t=kv[ln["to_node"]],
                                   i_max_ka=ln["max_i_ka"] * float(ln.get("parallel", 1) or 1)))
    for k, tr in enumerate(case.tables.get("Transformer", [])):
        if active(tr, "hv_node", "lv_node"):
            stamp = transformer_model(tr, kv[tr["hv_node"]], kv[tr["lv_node"]], s_base)
            branches.append(Branch("Transformer", k, str(tr["name"]), index[tr["hv_node"]],
                                   index[tr["lv_node"]], *stamp,
                                   kv_f=kv[tr["hv_node"]], kv_t=kv[tr["lv_node"]],
                                   sn_mva=tr["sn_mva"]))

    return NetworkModel(bus_names=list(index), index=index, base_mva=s_base,
                        slack=slack, pv=pv, pq=pq, vm_set=vm_set, va_set=va_set,
                        p_sch=p_sch, q_sch=q_sch, p_load=p_load, q_load=q_load, q_min=q_min,
                        q_max=q_max, y_shunt=y_shunt, branches=branches, topology=topo)


def build_ybus(model: NetworkModel) -> sp.csr_matrix:
    """n x n karmaşık bara admitans matrisi, SEYREK (CSR) formatta.

    Her dalın 2x2 stamp'i ve bara şöntleri (satır, sütun, değer) listesine
    eklenir; matris en sonda tek seferde kurulur. Aynı konuma gelen değerler
    (ör. paralel hatlar, köşegen) CSR'ye çevrilirken otomatik TOPLANIR.
    Yalnız sıfır olmayan elemanlar saklanır (IEEE-300'de 90.000 yerine ~1.100).
    Matris her çözümde tablolardan baştan kurulduğu için hat ekleme/çıkarma
    yeni sıfır olmayan konumları kendiliğinden getirir.
    Faz kaydıran trafo yoksa Y simetriktir (Y_ft = Y_tf)."""
    n = len(model.bus_names)
    rows: list[int] = []
    cols: list[int] = []
    vals: list[complex] = []
    for br in model.branches:
        rows += [br.f, br.f, br.t, br.t]
        cols += [br.f, br.t, br.f, br.t]
        vals += [br.yff, br.yft, br.ytf, br.ytt]
    for i, y in enumerate(model.y_shunt):
        if y != 0:
            rows.append(i)
            cols.append(i)
            vals.append(complex(y))
    return sp.coo_matrix((np.array(vals, dtype=complex), (rows, cols)),
                         shape=(n, n)).tocsr()


# =============================================================================
# MODULE 5-6 : DENKLEMLER VE ÇÖZÜCÜLER
# =============================================================================

def calc_power_injections(Y: sp.csr_matrix, vm: np.ndarray, va: np.ndarray
                          ) -> tuple[np.ndarray, np.ndarray]:
    """Verilen gerilimlerde baralardan şebekeye enjekte edilen P ve Q [pu].
        V = |V| e^(j*theta),   I = Y V,   S = V * conj(I)
    Bu, P_i = sum_k |V_i||V_k|(G_ik cos th_ik + B_ik sin th_ik) ve Q_i için
    verilen çift toplamın vektörel yazılışıdır. Y @ V seyrek matris-vektör
    çarpımıdır (yalnız sıfır olmayan elemanlar kullanılır)."""
    V = vm * np.exp(1j * va)
    S = V * np.conj(Y @ V)
    return S.real, S.imag


def reference_bus_values(case: Case, model: NetworkModel
                         ) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """Dosyadaki referans çözümü (Result_Node) iç bara sırasıyla döndürür:
    (|V| [pu], açı [rad], S_enjeksiyon [pu]). Referans yoksa None.

    Result_Node.p_mw / q_mvar 'tüketim' işaretlidir ve şönt tüketimini de
    içerir. Bizim S = V*conj(YV) şöntü Y-bus'ın içinde saydığı için
    karşılaştırırken şönt tüketimini geri ekleriz:
        S_enj = -(p + jq)_node + (p + jq)_şönt
    """
    res = case.reference.get("Result_Node")
    if not res:
        return None
    pos = {name: k for k, name in enumerate(res["node"])}
    if any(name not in pos for name in model.bus_names):
        return None
    order = [pos[name] for name in model.bus_names]
    vm = np.array([res["vm_pu"][k] for k in order], dtype=float)
    va = np.radians([res["va_degree"][k] for k in order])
    s_inj = -np.array([complex(res["p_mw"][k], res["q_mvar"][k]) for k in order])
    shunt_res = case.reference.get("Result_Shunt")
    if shunt_res:
        rows_by_id = {r["id"]: r for r in case.tables.get("Shunt", [])}
        for k, sid in enumerate(shunt_res["shunt_id"]):
            row = rows_by_id.get(sid)
            if row is not None and row["node"] in model.index:
                s_inj[model.index[row["node"]]] += complex(shunt_res["p_mw"][k],
                                                           shunt_res["q_mvar"][k])
    return vm, va, s_inj / model.base_mva


def ybus_summary(model: NetworkModel, Y: sp.csr_matrix) -> list[str]:
    """Arayüzde gösterilecek kısa Y-bus bilgisi (satır listesi)."""
    n = Y.shape[0]
    nnz = int(Y.count_nonzero())
    asym = abs(Y - Y.T).max() if nnz else 0.0
    return [
        f"  Size {n}x{n}, non-zeros {nnz} ({100 * nnz / n ** 2:.1f} %), stored as a "
        f"sparse (CSR) matrix, symmetric: {'yes' if asym < 1e-12 else 'no'}",
        f"  Slack = {', '.join(model.bus_names[i] for i in model.slack)}, "
        f"PV buses = {len(model.pv)}, "
        f"PQ buses = {len(model.pq)}, branches = {len(model.branches)}",
    ]


def export_ybus_csv(model: NetworkModel, Y: sp.csr_matrix, path: str | Path) -> None:
    """Y-bus'ın yalnız SIFIR OLMAYAN elemanlarını CSV olarak yazar:
        row_bus, col_bus, G_pu, B_pu      (Y_ik = G_ik + j B_ik)
    Satır sırasına, sonra sütun sırasına göre; sayılar tam hassasiyetle.
    Bir satırı olmayan (row_bus, col_bus) çifti sıfırdır (bağlantı yok)."""
    import csv
    coo = Y.tocoo()
    order = np.lexsort((coo.col, coo.row))
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["row_bus", "col_bus", "G_pu", "B_pu"])
        for k in order:
            y = complex(coo.data[k])
            if y != 0:
                writer.writerow([model.bus_names[coo.row[k]], model.bus_names[coo.col[k]],
                                 repr(y.real), repr(y.imag)])


def check_ybus_against_reference(case: Case) -> tuple[float, float] | None:
    """Y-bus kontrolü: referans gerilimleri bizim Y-bus'a koyup bara
    güçlerini hesaplar ve dosyadaki güçlerle karşılaştırır.
    En büyük fark (|dP| MW, |dQ| MVAr) döndürür; referans yoksa None.
    Y-bus doğruysa farklar ~1e-6 mertebesinde olmalı (dosyadaki yuvarlama)."""
    model = build_model(case)
    ref = reference_bus_values(case, model)
    if ref is None:
        return None
    vm, va, s_ref = ref
    P, Q = calc_power_injections(build_ybus(model), vm, va)
    dp = np.abs(P - s_ref.real).max() * model.base_mva
    dq = np.abs(Q - s_ref.imag).max() * model.base_mva
    return float(dp), float(dq)

def initial_voltage(case: Case, model: NetworkModel, settings: SolverSettings
                    ) -> tuple[np.ndarray, np.ndarray]:
    """Başlangıç gerilimleri (|V| pu, açı rad).
      flat start : |V| = 1, açılar = barının adasındaki slack açısı (genelde 0;
                   IEEE-118'de 30° olduğu için 0 yerine slack açısı kullanılır)
      aksi halde : vakanın son yakınsamış çözümü (varsa), yoksa flat start
    Her iki durumda slack ve PV baraların |V| değeri ayar değerine,
    slack açısı da kendi değerine sabitlenir (bunlar bilinmeyen değil)."""
    n = len(model.bus_names)
    vm = np.ones(n)
    va = model.va_set.copy()
    if not settings.flat_start and case.last_solution:
        for name, i in model.index.items():
            if name in case.last_solution:
                vm[i], va[i] = case.last_solution[name]
    vm[model.pv] = model.vm_set[model.pv]
    vm[model.slack] = model.vm_set[model.slack]
    va[model.slack] = model.va_set[model.slack]
    return vm, va


def mismatch_vector(p_sch: np.ndarray, q_sch: np.ndarray, P: np.ndarray, Q: np.ndarray,
                    pvpq: np.ndarray, pq: np.ndarray) -> np.ndarray:
    """f = [ P_sch - P_calc  (PV ve PQ baralar) ;
             Q_sch - Q_calc  (yalnız PQ baralar) ]
    Slack barada denklem yok; PV barada Q bilinmeyen olduğu için Q denklemi yok.
    SIRA ÖNEMLİ: pvpq = [pv, pq] sırası Jacobian ve güncellemede de aynı.
    pq ve q_sch parametre olarak verilir çünkü Q limiti uygulanınca bazı PV
    baralar PQ'ya geçer (solve_newton_raphson)."""
    dP = p_sch[pvpq] - P[pvpq]
    dQ = q_sch[pq] - Q[pq]
    return np.concatenate([dP, dQ])


def build_jacobian(Y: sp.csr_matrix, vm: np.ndarray, va: np.ndarray,
                   P: np.ndarray, Q: np.ndarray,
                   pvpq: np.ndarray, pq: np.ndarray) -> sp.csc_matrix:
    """Polar Jacobian  J = [[H, N], [M, L]], SEYREK (CSC) formatta.
        H = dP/dθ,  N = dP/d|V|,  M = dQ/dθ,  L = dQ/d|V|

    Köşegen dışı (i ≠ k), θ_ik = θ_i - θ_k, Y_ik = G_ik + jB_ik:
        H_ik =  V_i V_k (G_ik sin θ_ik - B_ik cos θ_ik)
        N_ik =  V_i     (G_ik cos θ_ik + B_ik sin θ_ik)
        M_ik = -V_i V_k (G_ik cos θ_ik + B_ik sin θ_ik)
        L_ik =  V_i     (G_ik sin θ_ik - B_ik cos θ_ik)
    Köşegen (P_i, Q_i o anki hesaplanan enjeksiyonlar):
        H_ii = -Q_i - B_ii V_i^2        N_ii = P_i / V_i + G_ii V_i
        M_ii =  P_i - G_ii V_i^2        L_ii = Q_i / V_i - B_ii V_i

    Y_ik = 0 ise (bağlantı yok) bütün türevler de 0'dır. Bu yüzden formüller
    YALNIZ Y'nin sıfır olmayan köşegen dışı konumlarında (i, k) ve köşegende
    hesaplanır (numpy dizileriyle, hepsi birden). H, N, M, L aynı seyreklik
    yapısıyla n x n seyrek matris olarak kurulur; sonra gereken satır/sütunlar
    (pvpq, pq) seçilip dört blok tek bir seyrek J'de birleştirilir.
    """
    n = len(vm)
    coo = Y.tocoo()
    off = coo.row != coo.col                       # köşegen dışı sıfır olmayanlar
    i, k = coo.row[off], coo.col[off]
    G, B = coo.data[off].real, coo.data[off].imag
    th = va[i] - va[k]
    a = G * np.cos(th) + B * np.sin(th)            # G cos + B sin
    b = G * np.sin(th) - B * np.cos(th)            # G sin - B cos
    d = Y.diagonal()
    Gd, Bd = d.real, d.imag
    diag = np.arange(n)
    rows = np.concatenate([i, diag])
    cols = np.concatenate([k, diag])

    def block(off_vals: np.ndarray, diag_vals: np.ndarray) -> sp.csr_matrix:
        """Köşegen dışı + köşegen değerlerinden n x n seyrek blok."""
        return sp.csr_matrix((np.concatenate([off_vals, diag_vals]), (rows, cols)),
                             shape=(n, n))

    H = block(vm[i] * vm[k] * b, -Q - Bd * vm ** 2)
    N = block(vm[i] * a, P / vm + Gd * vm)
    M = block(-vm[i] * vm[k] * a, P - Gd * vm ** 2)
    L = block(vm[i] * b, Q / vm - Bd * vm)
    if len(pq) == 0:                               # PQ bara yoksa yalnız H
        return H[pvpq][:, pvpq].tocsc()
    return sp.bmat([[H[pvpq][:, pvpq], N[pvpq][:, pq]],
                    [M[pq][:, pvpq], L[pq][:, pq]]], format="csc")


def check_q_limits(model: NetworkModel, Q: np.ndarray, pv: np.ndarray
                   ) -> list[QLimitViolation]:
    """Verilen PV baralardaki generatörlerin reaktif güç limitlerini kontrol eder.

    PV barada |V| sabit tutulur, generatörün ürettiği Q çözümden bulunur:
        Q_gen = Q_hesaplanan + Q_yük
    (Q_hesaplanan = V*conj(YV) baranın şebekeye net enjeksiyonu; şönt Y-bus'ın
    içinde olduğu için ayrıca eklenmez.) Bir barada birden fazla generatör
    varsa limitleri toplanmıştır (build_model). PV'ye çevrilen ExternalGrid
    baralarının limiti sonsuzdur, yani hiçbir zaman ihlal çıkmaz. Slack
    baraların limitleri kontrol edilmez (slack dengeyi sağlamak zorunda).
    """
    tol = 1e-6                                      # pu (= 1e-4 MVAr): yuvarlama payı
    s_base = model.base_mva
    out = []
    for i in pv:
        q_gen = Q[i] + model.q_load[i]
        if q_gen > model.q_max[i] + tol:
            side = "upper"
        elif q_gen < model.q_min[i] - tol:
            side = "lower"
        else:
            continue
        out.append(QLimitViolation(model.bus_names[i], float(q_gen * s_base),
                                   float(model.q_min[i] * s_base),
                                   float(model.q_max[i] * s_base), side))
    return out


def newton_raphson_loop(Y: sp.csr_matrix, vm: np.ndarray, va: np.ndarray,
                        p_sch: np.ndarray, q_sch: np.ndarray,
                        pv: np.ndarray, pq: np.ndarray, settings: SolverSettings,
                        history: list[float],
                        progress: Callable[[int, float], None] | None = None,
                        best: dict[str, Any] | None = None
                        ) -> tuple[bool, int, str]:
    """Polar Newton-Raphson iterasyonları (vm, va YERİNDE güncellenir).

      1. P, Q = calc_power_injections(Y, |V|, θ)
      2. f = mismatch_vector(...);  hata = max |f|
      3. hata < tolerans ise yakınsadı -> çık
      4. J = build_jacobian(...);  J Δx = f  seyrek LU ile (spla.splu, ters matris YOK)
      5. θ[pv+pq] += Δx[:npvpq],   |V|[pq] += Δx[npvpq:]
    max_iter'e ulaşılırsa, Jacobian tekil olursa ya da sayılar ıraksarsa
    program çökmez; (False, iterasyon, sebep) döner.
    history'ye her iterasyonun hatası eklenir; progress'e verilen iterasyon
    numarası Q limiti geçişleri boyunca kesintisiz artar.
    best verilirse, hatası EN KÜÇÜK iterasyonun gerilimleri içine kopyalanır;
    yalnız yakınsamama teşhisinde kullanılır, iterasyonları etkilemez.
    """
    pvpq = np.concatenate([pv, pq])
    npvpq = len(pvpq)
    iterations = 0
    while True:
        P, Q = calc_power_injections(Y, vm, va)
        f = mismatch_vector(p_sch, q_sch, P, Q, pvpq, pq)
        err = float(np.max(np.abs(f))) if f.size else 0.0
        history.append(err)
        if progress is not None:
            progress(len(history) - 1, err)
        if not math.isfinite(err):
            return False, iterations, "diverged (mismatch is not finite)"
        if best is not None and err < best.get("err", math.inf):
            best.update(err=err, pass_iteration=iterations, iteration=len(history) - 1,
                        f=f.copy(), vm=vm.copy(), va=va.copy())
        if err < settings.tolerance:
            return True, iterations, ""
        if iterations >= settings.max_iter:
            return False, iterations, f"maximum number of iterations ({settings.max_iter}) reached"
        J = build_jacobian(Y, vm, va, P, Q, pvpq, pq)
        try:
            # Seyrek LU (SuperLU): yalnız sıfır olmayanlarla çalışır; satır/sütunları
            # fill-in (LU'da sıfırın dolması) az olacak şekilde yeniden sıralar (COLAMD).
            dx = spla.splu(J).solve(f)
        except RuntimeError:                       # SuperLU: "Factor is exactly singular"
            return False, iterations, "the Jacobian is singular"
        va[pvpq] += dx[:npvpq]
        vm[pq] += dx[npvpq:]
        iterations += 1
        if np.any(vm[pq] <= 0):
            return False, iterations, "diverged (a voltage magnitude became zero or negative)"


def diagnose_divergence(model: NetworkModel, best: dict[str, Any],
                        pv: np.ndarray, pq: np.ndarray, count: int = 5) -> list[str]:
    """Yakınsamayan çözümde sorunun NEREDE olduğunu gösterir.

    Son iterasyon kullanılmaz: ıraksayan Newton'da sayılar orada anlamsızdır
    (ör. |V| = -14 pu). Bunun yerine max |f| değeri en küçük olan iterasyona
    bakılır: (1) mismatch'i en büyük baralar, (2) |V| en düşük baralar.
    Bunlar bir ÇÖZÜM değildir, yalnız ipucudur."""
    if not best:
        return []
    if best["pass_iteration"] == 0 and best["iteration"] > 0:      # Q limiti geçişinin başı
        return ["Diagnosis: the mismatch only grew after the last PV→PQ switching; the network "
                "probably needs more reactive power than the generator limits allow."]
    if best["pass_iteration"] == 0:
        return ["Diagnosis: the mismatch never became smaller than at the starting point. Check the "
                "input data (impedances, units, set-points) or try the other start (Flat start on/off)."]
    pvpq = np.concatenate([pv, pq])
    f = best["f"]
    worst: dict[int, str] = {}                      # bara -> "P -12.3 MW" (bara başına en büyüğü)
    for k in np.argsort(-np.abs(f)):
        is_p = k < len(pvpq)
        bus = int(pvpq[k] if is_p else pq[k - len(pvpq)])
        if bus not in worst:
            worst[bus] = (f"{'P' if is_p else 'Q'} {f[k] * model.base_mva:+.2f} "
                          f"{'MW' if is_p else 'MVAr'}")
        if len(worst) == count:
            break
    low = np.argsort(best["vm"])[:count]
    return [f"Diagnosis at iteration {best['iteration']} (smallest max mismatch = {best['err']:.2e} pu; "
            "NOT a solution, only shows where the problem is):",
            "Diagnosis - largest mismatch: "
            + ", ".join(f"{model.bus_names[b]} ({t})" for b, t in worst.items()),
            "Diagnosis - lowest |V|: "
            + ", ".join(f"{model.bus_names[int(b)]} ({best['vm'][b]:.3f} pu)" for b in low)]


def solve_newton_raphson(case: Case, settings: SolverSettings,
                         progress: Callable[[int, float], None] | None = None
                         ) -> LoadFlowResult:
    """Polar koordinatlarda Newton-Raphson yük akışı (+ isteğe bağlı Q limitleri).

    Q limitleri kapalıysa: newton_raphson_loop bir kez çalışır. Limit dışı
    generatörler yalnızca bilgi olarak raporlanır.

    Q limitleri açıksa (TEK YÖNLÜ PV -> PQ dönüşümü):
      1. NR yakınsar.
      2. Her PV bara için Q_gen = Q_hesap + Q_yük hesaplanır (check_q_limits).
      3. Limiti aşan baralar PQ'ya çevrilir, Q'ları aşılan limite sabitlenir:
             Q_sch = Q_limit - Q_yük     (|V| artık serbest)
      4. Son çözümden devam edilerek yeniden çözülür; ihlal kalmayana kadar
         tekrarlanır. Her geçişte en az bir bara PQ'ya geçtiği için döngü en
         fazla (PV bara sayısı) kez döner.
    PQ'ya geçen bara bir daha PV'ye döndürülmez. Çözüm sonunda, gerilimi
    "PV'ye dönebilir" tarafında kalan baralar için bilgi notu yazılır:
    Qmax'ta dönüp |V| > V_set olan ya da Qmin'de dönüp |V| < V_set olan bara.

    Yakınsamazsa (v8): dağılan son iterasyonun sayıları gösterilmez. Önceki bir
    geçiş yakınsadıysa tablolar o geçişi gösterir (shown = "previous"), yoksa
    boş kalır (shown = "none"); her iki durumda diagnosis satırları yazılır.
    """
    model = build_model(case)
    Y = build_ybus(model)
    s_base = model.base_mva
    vm, va = initial_voltage(case, model, settings)
    pv, pq = model.pv.copy(), model.pq.copy()
    q_sch = model.q_sch.copy()
    switched: dict[int, str] = {}                  # bara indeksi -> "Qmax" / "Qmin"
    history: list[float] = []
    iterations = 0
    passes = 0
    # son yakınsayan geçiş: (vm, va, pv, o geçişteki PV->PQ dönüşümleri)
    last_ok: tuple[np.ndarray, np.ndarray, np.ndarray, dict[int, str]] | None = None
    while True:
        best: dict[str, Any] = {}
        converged, its, reason = newton_raphson_loop(Y, vm, va, model.p_sch, q_sch,
                                                     pv, pq, settings, history, progress, best)
        iterations += its
        passes += 1
        if not converged or not settings.enforce_q_limits:
            break
        last_ok = (vm.copy(), va.copy(), pv.copy(), dict(switched))
        P, Q = calc_power_injections(Y, vm, va)
        violations = check_q_limits(model, Q, pv)
        if not violations:
            break
        for v in violations:                       # PV -> PQ, Q = limit
            i = model.index[v.bus]
            at_max = v.side == "upper"
            q_lim = model.q_max[i] if at_max else model.q_min[i]
            q_sch[i] = q_lim - model.q_load[i]
            switched[i] = "Qmax" if at_max else "Qmin"
        pv = np.array([i for i in pv if i not in switched], dtype=int)
        pq = np.array(sorted(set(pq.tolist()) | set(switched)), dtype=int)

    shown = "solution"
    diagnosis: list[str] = []
    shown_switched = switched
    if not converged:
        diagnosis = diagnose_divergence(model, best, pv, pq)
        if last_ok is not None:
            shown = "previous"
            vm, va, pv, shown_switched = last_ok
        else:
            shown = "none"
            if best:                                # yalnız sonlu sayı kalsın; tabloda gösterilmez
                vm, va = best["vm"], best["va"]

    P, Q = calc_power_injections(Y, vm, va)
    # şöntün çektiği güç: S_sh = |V|^2 * conj(y_sh)
    s_shunt = vm ** 2 * np.conj(model.y_shunt) * s_base
    bus_types = ["pq"] * len(model.bus_names)
    for i in model.pv:
        bus_types[i] = "pv"
    pv_grid_buses = {model.index[e["node"]] for e in model.topology.pv_grids}
    for i in pv_grid_buses:
        bus_types[i] = "pv (ExtGrid)"
    for i, side in shown_switched.items():
        bus_types[i] = f"pq ({side})"
    for i in model.slack:
        bus_types[i] = "slack"
    flows = compute_branch_flows(model, vm, va) if shown != "none" else []
    p_loss, q_loss = compute_total_losses(flows) if shown != "none" else (math.nan, math.nan)
    q_violations = check_q_limits(model, Q, pv) if shown != "none" else []

    notes = list(model.topology.notes)
    if switched:
        notes.append((NOTE_QLIMIT, f"Q limits enforced: {len(switched)} PV bus(es) switched to PQ: "
                     + ", ".join(f"{model.bus_names[i]} (at {side} = "
                                 f"{(model.q_max[i] if side == 'Qmax' else model.q_min[i]) * s_base:g} MVAr)"
                                 for i, side in switched.items()) + "."))
        could_return = [model.bus_names[i] for i, side in switched.items()
                        if (side == "Qmax" and vm[i] > model.vm_set[i] + 1e-6)
                        or (side == "Qmin" and vm[i] < model.vm_set[i] - 1e-6)]
        if converged and could_return:
            notes.append((NOTE_WARNING, "Could return to PV (|V| is on the set-point side; "
                          f"one-way switching keeps them PQ): {_name_list(could_return)}."))
        if not converged:
            # İlk geçiş (limitsiz) yakınsadı, limitler uygulanınca yakınsamadı:
            # büyük olasılıkla sistem gereken reaktif gücü sağlayamıyor.
            notes.append((NOTE_WARNING, "The case converges without Q limits, but no solution was found "
                         f"after switching {len(switched)} bus(es) to PQ. The generators "
                         "probably cannot supply the required reactive power (possible "
                         "voltage collapse). Solve without 'Enforce Q limits' to see the "
                         "unlimited solution and the Q violations."))

    if converged:
        message = (f"Converged in {iterations} iteration(s), "
                   f"max mismatch = {history[-1]:.2e} pu.")
        if settings.enforce_q_limits and switched:
            message += (f" Q limits enforced: {len(switched)} PV bus(es) switched to PQ "
                        f"({passes} pass(es)).")
        elif q_violations:
            message += (f" {len(q_violations)} generator bus(es) outside their Q limits "
                        "(Q limits not enforced).")
    else:
        stage = f" (Q-limit pass {passes})" if passes > 1 else ""
        message = (f"NOT CONVERGED: {reason}{stage} after {iterations} iteration(s), "
                   f"max mismatch = {history[-1]:.2e} pu. Results are not valid.")
    return LoadFlowResult(
        converged=converged, iterations=iterations, mismatch_history=history,
        bus_names=model.bus_names, vm_pu=vm, va_deg=np.degrees(va),
        p_inj_mw=P * s_base, q_inj_mvar=Q * s_base,
        total_p_loss_mw=p_loss, total_q_loss_mvar=q_loss,
        branch_flows=flows, bus_types=bus_types,
        p_load_mw=model.p_load * s_base, q_load_mvar=model.q_load * s_base,
        p_shunt_mw=s_shunt.real, q_shunt_mvar=s_shunt.imag,
        q_violations=q_violations,
        q_switched={model.bus_names[i]: side for i, side in shown_switched.items()},
        topology=model.topology, notes=notes, message=message,
        shown=shown, diagnosis=diagnosis)


# Arayüzdeki yöntem listesi. Yeni yöntem = yeni fonksiyon + buraya bir satır.
SOLVERS: dict[str, Callable[..., LoadFlowResult]] = {
    SolverMethod.NEWTON_RAPHSON: solve_newton_raphson,
}


# =============================================================================
# MODULE 7 : SON İŞLEMLER (DAL AKIŞLARI, KAYIPLAR)
# =============================================================================

def compute_branch_flows(model: NetworkModel, vm: np.ndarray, va: np.ndarray
                         ) -> list[BranchFlow]:
    """Her dalın iki ucundaki kompleks güç (Adım 2'deki 2x2 model kullanılır):
        I_f = Y_ff V_f + Y_ft V_t,   S_f = V_f conj(I_f)
        I_t = Y_tf V_f + Y_tt V_t,   S_t = V_t conj(I_t)
        dal kaybı = S_f + S_t   (baraya giren iki gücün toplamı)
    Q kaybı negatif çıkabilir: hat şarjı reaktif güç üretir.

    Uç akımı [kA]:  I = |S| / (sqrt(3) * |V|_pu * base_kv)     (S MVA, V kV)
    Yüklenme %:
        hat  : max(I_f, I_t) / max_i_ka * 100
        trafo: max(|S_hv|/|V_hv|, |S_lv|/|V_lv|) / sn_mva * 100
               (anma akımına göre; |V| = 1 pu iken |S|/sn ile aynı)
    """
    V = vm * np.exp(1j * va)
    s_base = model.base_mva
    flows = []
    for br in model.branches:
        vf, vt = V[br.f], V[br.t]
        s_f = vf * np.conj(br.yff * vf + br.yft * vt) * s_base
        s_t = vt * np.conj(br.ytf * vf + br.ytt * vt) * s_base
        loss = s_f + s_t
        i_f = abs(s_f) / (math.sqrt(3) * abs(vf) * br.kv_f) if br.kv_f else 0.0
        i_t = abs(s_t) / (math.sqrt(3) * abs(vt) * br.kv_t) if br.kv_t else 0.0
        loading: float | None = None
        if br.i_max_ka > 0:
            loading = max(i_f, i_t) / br.i_max_ka * 100
        elif br.sn_mva > 0:
            loading = max(abs(s_f) / abs(vf), abs(s_t) / abs(vt)) / br.sn_mva * 100
        flows.append(BranchFlow(br.section, br.row, br.name, model.bus_names[br.f],
                                model.bus_names[br.t], float(s_f.real), float(s_f.imag),
                                float(s_t.real), float(s_t.imag),
                                float(loss.real), float(loss.imag),
                                float(i_f), float(i_t), loading))
    return flows


def compute_total_losses(flows: list[BranchFlow]) -> tuple[float, float]:
    """Toplam kayıp = bütün dal (hat + trafo) kayıplarının toplamı [MW, MVAr].
    Tanım: bara şöntlerinin tükettiği güç kayba DAHİL DEĞİL (o bir yüktür);
    hat şarjı ve trafo mıknatıslanma kolu dalın parçası olduğu için dahil.
    Referans dosyalardaki Result_Line + Result_Transformer kayıplarıyla aynı
    tanımdır."""
    return (sum(fl.p_loss_mw for fl in flows), sum(fl.q_loss_mvar for fl in flows))


def compare_with_reference(case: Case, result: LoadFlowResult) -> dict[str, float] | None:
    """Sonucu dosyadaki referans çözümle karşılaştırır. Referans yoksa (ya da
    vaka değiştirildiği için silindiyse) None. Döndürülen sözlük:
        dv_pu   : max ||V| - |V|_ref|
        dth_deg : max |θ - θ_ref|   [derece]
        dp_loss_mw, dq_loss_mvar : toplam kayıp farkları"""
    res = case.reference.get("Result_Node")
    if not res:
        return None
    pos = {name: k for k, name in enumerate(res["node"])}
    if any(name not in pos for name in result.bus_names):
        return None
    vm_ref = np.array([res["vm_pu"][pos[nm]] for nm in result.bus_names])
    va_ref = np.array([res["va_degree"][pos[nm]] for nm in result.bus_names])
    out = {"dv_pu": float(np.max(np.abs(result.vm_pu - vm_ref))),
           "dth_deg": float(np.max(np.abs(result.va_deg - va_ref)))}
    lines, trafos = case.reference.get("Result_Line"), case.reference.get("Result_Transformer")
    if lines and trafos:
        p_ref = sum(lines["pl_mw"]) + sum(trafos["pl_mw"])
        q_ref = sum(lines["ql_mvar"]) + sum(trafos["ql_mvar"])
        out["p_loss_ref_mw"] = p_ref
        out["q_loss_ref_mvar"] = q_ref
        out["dp_loss_mw"] = abs(result.total_p_loss_mw - p_ref)
        out["dq_loss_mvar"] = abs(result.total_q_loss_mvar - q_ref)
    return out


# --- Sonuç tabloları -----------------------------------------------------------
# Arayüz bu satırları olduğu gibi gösterir (hiç hesap yapmaz).
# (anahtar, sütun başlığı) çiftleri; değer None ise hücre boş kalır.
BUS_RESULT_COLUMNS = [
    ("bus", "Bus"), ("type", "Type"), ("vm_pu", "|V| [pu]"), ("va_deg", "Angle [°]"),
    ("p_gen_mw", "P gen [MW]"), ("q_gen_mvar", "Q gen [MVAr]"),
    ("p_load_mw", "P load [MW]"), ("q_load_mvar", "Q load [MVAr]"),
    ("q_shunt_mvar", "Q shunt [MVAr]"), ("status", "Status"),
]
BRANCH_RESULT_COLUMNS = [
    ("type", "Type"), ("name", "Name"), ("from", "From / HV"), ("to", "To / LV"),
    ("p_from_mw", "P from [MW]"), ("q_from_mvar", "Q from [MVAr]"),
    ("p_to_mw", "P to [MW]"), ("q_to_mvar", "Q to [MVAr]"),
    ("p_loss_mw", "P loss [MW]"), ("q_loss_mvar", "Q loss [MVAr]"),
    ("loading_pct", "Loading [%]"), ("status", "Status"),
]


def is_generator_type(bus_type: str) -> bool:
    """Bu tipteki barada üretim (generatör / ExternalGrid) var mı?
    slack, pv, "pv (ExtGrid)" ve Q limiti yüzünden PQ'ya geçen "pq (Qmax/Qmin)"."""
    return bus_type in ("slack", "pv", "pv (ExtGrid)") or bus_type.startswith("pq (")


@dataclass
class GenerationLimit:
    """Üretim olan bir baranın çalışma noktası ve limitleri (generator_limits).
    Limit None ise: dosyada verilmemiş ya da uygulanmıyor."""
    bus: str
    is_slack: bool
    p_mw: float
    q_mvar: float
    p_min: float | None
    p_max: float | None
    q_min: float | None
    q_max: float | None

    def problems(self) -> list[str]:
        """Limit dışı büyüklükler, ör. ["P > Pmax (332.4)", "Q < Qmin (0)"]."""
        out = []
        tol = 1e-3                                  # MW / MVAr: yuvarlama ve tolerans payı
        for label, value, lo, hi in (("P", self.p_mw, self.p_min, self.p_max),
                                     ("Q", self.q_mvar, self.q_min, self.q_max)):
            if hi is not None and value > hi + tol:
                out.append(f"{label} > {label}max ({hi:g})")
            elif lo is not None and value < lo - tol:
                out.append(f"{label} < {label}min ({lo:g})")
        return out


def generator_limits(case: Case, result: LoadFlowResult) -> list[GenerationLimit]:
    """Her üretim barasının P, Q değeri ve limitleri (slack DAHİL).

    Aynı baradaki elemanların (Generator, slack ise ExternalGrid) limitleri
    toplanır. min = max = 0 "limit verilmemiş" sayılır. Slack'in limitleri yalnız
    RAPORLANIR: slack güç dengesini sağlamak zorunda olduğu için çözümde
    sınırlanmaz. PV'ye çevrilen ExternalGrid'in P'si 0, Q'su limitsizdir; atlanır.
    Gösterilecek geçerli çözüm yoksa (shown = "none") liste boştur (v9)."""
    if result.shown == "none":
        return []
    units: dict[str, list[dict[str, Any]]] = {}
    for g in case.tables.get("Generator", []):
        if in_service(g):
            units.setdefault(g["node"], []).append(g)
    if result.topology is not None:
        for e in result.topology.slack_grids:
            units.setdefault(e["node"], []).append(e)

    def total(rows: list[dict[str, Any]], lo: str, hi: str) -> tuple[float | None, float | None]:
        if any(r[lo] == 0 and r[hi] == 0 for r in rows):
            return None, None
        return sum(r[lo] for r in rows), sum(r[hi] for r in rows)

    out = []
    for i, name in enumerate(result.bus_names):
        kind = result.bus_types[i]
        if not is_generator_type(kind) or kind == "pv (ExtGrid)" or name not in units:
            continue
        p_min, p_max = total(units[name], "min_p_mw", "max_p_mw")
        q_min, q_max = total(units[name], "min_q_mvar", "max_q_mvar")
        out.append(GenerationLimit(name, kind == "slack",
                                   float(result.p_inj_mw[i] + result.p_load_mw[i]),
                                   float(result.q_inj_mvar[i] + result.q_load_mvar[i]),
                                   p_min, p_max, q_min, q_max))
    return out


def bus_result_rows(case: Case, result: LoadFlowResult) -> list[dict[str, Any]]:
    """Bara sonuç tablosu (Node tablosu sırasıyla, enerjisiz baralar dahil).
    Generatör sütunları yalnız üretim olan barada dolu:
        P_gen = P_enj + P_yük,   Q_gen = Q_enj + Q_yük
    (P_enj = V*conj(YV); şönt Y-bus'ın içinde olduğu için ayrıca eklenmez.)
    Q shunt: şöntün ÇEKTİĞİ reaktif güç (negatif = kapasitif, güç verir).
    Status: |V| limit dışı, generatör Q'su limit dışı (Q limitleri kapalıyken),
    PV->PQ dönüşümü ya da enerjisiz bara. '_flag' satırı kırmızı gösterir;
    PV->PQ dönüşümü bir ihlal değil, bilgi olduğu için kırmızı değildir.
    Enerjisiz barada |V| = 0, açı boş, yük sütunları kaybedilen yükü gösterir.
    v8: generatör ve slack P limitleri ile slack Q limiti de Status'ta görünür.
    Gösterilecek geçerli çözüm yoksa (shown = "none") tablo boştur."""
    if result.shown == "none":
        return []
    gen_limits = {g.bus: g for g in generator_limits(case, result)}
    limits = {r["name"]: (r.get("min_vm_pu"), r.get("max_vm_pu"))
              for r in case.tables["Node"]}
    q_viol = {v.bus: v for v in result.q_violations}
    pos = {name: i for i, name in enumerate(result.bus_names)}
    topo = result.topology
    rows = []
    for node in case.tables["Node"]:
        name = node["name"]
        if name not in pos:                                 # enerjisiz / devre dışı
            reason = topo.off.get(name, "Not solved") if topo else "Not solved"
            p_off, q_off = topo.off_load.get(name, (0.0, 0.0)) if topo else (0.0, 0.0)
            rows.append({"bus": name, "type": "-", "vm_pu": 0.0, "va_deg": None,
                         "p_gen_mw": None, "q_gen_mvar": None,
                         "p_load_mw": p_off, "q_load_mvar": q_off, "q_shunt_mvar": None,
                         "status": reason, "_flag": True})
            continue
        i = pos[name]
        is_gen = is_generator_type(result.bus_types[i])
        vm = float(result.vm_pu[i])
        vmin, vmax = limits.get(name, (None, None))
        problems = []
        if isinstance(vmin, (int, float)) and vm < vmin - 1e-9:
            problems.append(f"V < min ({vmin:g})")
        elif isinstance(vmax, (int, float)) and vm > vmax + 1e-9:
            problems.append(f"V > max ({vmax:g})")
        if name in q_viol:
            v = q_viol[name]
            problems.append(f"Q > Qmax ({v.q_max_mvar:g})" if v.side == "upper"
                            else f"Q < Qmin ({v.q_min_mvar:g})")
        if name in gen_limits:                              # P limitleri; slack'te Q da
            g = gen_limits[name]
            problems += [t for t in g.problems() if t.startswith("P") or g.is_slack]
        info = [f"PV→PQ at {result.q_switched[name]}"] if name in result.q_switched else []
        status = "; ".join(problems + info)
        rows.append({
            "bus": name, "type": result.bus_types[i], "vm_pu": vm,
            "va_deg": float(result.va_deg[i]),
            "p_gen_mw": float(result.p_inj_mw[i] + result.p_load_mw[i]) if is_gen else None,
            "q_gen_mvar": float(result.q_inj_mvar[i] + result.q_load_mvar[i]) if is_gen else None,
            "p_load_mw": float(result.p_load_mw[i]), "q_load_mvar": float(result.q_load_mvar[i]),
            "q_shunt_mvar": float(result.q_shunt_mvar[i]) if result.q_shunt_mvar[i] != 0 else None,
            "status": status, "_flag": bool(problems),
        })
    return rows


def branch_result_rows(result: LoadFlowResult) -> list[dict[str, Any]]:
    """Dal sonuç tablosu; yüklenmesi %100'ü aşan dallar 'Overloaded'."""
    rows = []
    for fl in result.branch_flows:
        overloaded = fl.loading_pct is not None and fl.loading_pct > 100
        rows.append({
            "type": fl.section, "name": fl.name, "from": fl.from_bus, "to": fl.to_bus,
            "p_from_mw": fl.p_from_mw, "q_from_mvar": fl.q_from_mvar,
            "p_to_mw": fl.p_to_mw, "q_to_mvar": fl.q_to_mvar,
            "p_loss_mw": fl.p_loss_mw, "q_loss_mvar": fl.q_loss_mvar,
            "loading_pct": fl.loading_pct,
            "status": "Overloaded" if overloaded else "", "_flag": overloaded,
        })
    return rows


def result_summary(case: Case, result: LoadFlowResult) -> list[str]:
    """Sonuç sekmesinin üstündeki özet satırları. Yakınsamadıysa önce teşhis
    satırları gelir; gösterilecek geçerli çözüm yoksa sayısal özet yazılmaz."""
    head = [result.message]
    if result.shown == "none":
        return head + ["TABLES ARE EMPTY: there is no converged solution to show."] + result.diagnosis
    if result.shown == "previous":
        head += ["TABLES SHOW THE LAST CONVERGED SOLUTION (the previous Q-limit pass, before the last "
                 "PV→PQ switching). It violates the generator Q limits marked in red."] + result.diagnosis
    gen = [i for i, t in enumerate(result.bus_types) if is_generator_type(t)]
    p_gen = float(sum(result.p_inj_mw[i] + result.p_load_mw[i] for i in gen))
    q_gen = float(sum(result.q_inj_mvar[i] + result.q_load_mvar[i] for i in gen))
    p_load, q_load = float(result.p_load_mw.sum()), float(result.q_load_mvar.sum())
    p_sh, q_sh = float(result.p_shunt_mw.sum()), float(result.q_shunt_mvar.sum())
    # Güç dengesi: üretim = yük + şönt + kayıp  (P ve Q için)
    p_bal = p_gen - p_load - p_sh - result.total_p_loss_mw
    q_bal = q_gen - q_load - q_sh - result.total_q_loss_mvar
    slacks = [i for i, t in enumerate(result.bus_types) if t == "slack"]
    lo, hi = int(np.argmin(result.vm_pu)), int(np.argmax(result.vm_pu))
    n_v = sum(1 for r in bus_result_rows(case, result) if "V <" in r["status"] or "V >" in r["status"])
    n_q = len(result.q_violations)
    n_ol = sum(1 for r in branch_result_rows(result) if r["_flag"])
    lines = head + [
        f"TOTAL LOSSES:  P = {result.total_p_loss_mw:.4f} MW,   Q = {result.total_q_loss_mvar:.4f} MVAr"
        "   (lines + transformers)",
        f"Generation: P = {p_gen:.3f} MW, Q = {q_gen:.3f} MVAr   |   "
        f"Load: P = {p_load:.3f} MW, Q = {q_load:.3f} MVAr   |   "
        f"Shunts: P = {p_sh:.3f} MW, Q = {q_sh:.3f} MVAr",
        "   |   ".join(f"Slack ({result.bus_names[s]}): P = "
                       f"{result.p_inj_mw[s] + result.p_load_mw[s]:.3f} MW, "
                       f"Q = {result.q_inj_mvar[s] + result.q_load_mvar[s]:.3f} MVAr"
                       for s in slacks)
        + f"   |   Power balance error: P = {p_bal:.1e} MW, Q = {q_bal:.1e} MVAr",
        f"|V| min = {result.vm_pu[lo]:.4f} pu ({result.bus_names[lo]}), "
        f"max = {result.vm_pu[hi]:.4f} pu ({result.bus_names[hi]})   |   "
        f"Voltage limit violations: {n_v}   |   Generator Q limit violations: {n_q}   |   "
        f"PV→PQ switched: {len(result.q_switched)}   |   Overloaded branches: {n_ol}",
    ]
    # P limitleri (bütün generatörler) ve slack'in Q limiti: yalnız raporlanır
    outside = [f"{g.bus}{' (slack)' if g.is_slack else ''}: "
               f"P = {g.p_mw:.1f} MW, Q = {g.q_mvar:.1f} MVAr, " + ", ".join(texts)
               for g in generator_limits(case, result)
               if (texts := [t for t in g.problems() if t.startswith("P") or g.is_slack])]
    if outside:
        lines.append("Operating limits exceeded (reported only, not enforced): "
                     + "; ".join(outside[:5]) + (f" ... (+{len(outside) - 5})" if len(outside) > 5 else ""))
    topo = result.topology
    if topo is not None and topo.off:
        lines.append(f"De-energized / out-of-service buses: {len(topo.off)}   |   "
                     f"Load not supplied: P = {topo.lost_p_mw:.3f} MW, "
                     f"Q = {topo.lost_q_mvar:.3f} MVAr")
    cmp = compare_with_reference(case, result)
    if cmp is not None and result.converged:
        text = (f"Reference comparison: max |dV| = {cmp['dv_pu']:.1e} pu, "
                f"max |dθ| = {cmp['dth_deg']:.1e}°")
        if "dp_loss_mw" in cmp:
            text += (f", loss diff: P = {cmp['dp_loss_mw']:.1e} MW, "
                     f"Q = {cmp['dq_loss_mvar']:.1e} MVAr")
        lines.append(text)
    return lines


NOTE_LABELS = {NOTE_DEENERGIZED: "DE-ENERGIZED", NOTE_SLACK: "slack",
               NOTE_QLIMIT: "Q limits", NOTE_WARNING: "note"}


def export_results_csv(case: Case, result: LoadFlowResult, path: str | Path,
                       outdated: bool = False) -> list[Path]:
    """Sonuçları dışa aktarır. path = "klasör/ieee14" (uzantı varsa atılır):
        ieee14_buses.csv      Buses tablosunun tamamı (enerjisiz baralar dahil)
        ieee14_branches.csv   Branches tablosunun tamamı
        ieee14_summary.txt    durum, ayarlar, özet satırları ve bütün notlar
    CSV'ler standarttır: virgül ayırıcı, ondalık nokta, UTF-8; başlıklar
    BUS_/BRANCH_RESULT_COLUMNS anahtarlarıdır (vm_pu, p_from_mw ...).
    Sayılar ekrandaki gibi yuvarlanmadan, tam hassasiyetle yazılır; boş
    hücre = değer yok (ör. generatör olmayan barada P gen).
    Yakınsamamış ya da güncel olmayan (outdated) sonuç da yazılır ama özet
    dosyasının başına uyarı konur. Yazılan dosyaların listesi döner."""
    import csv
    import datetime
    base = Path(path)
    if base.suffix.lower() in (".csv", ".txt"):
        base = base.with_suffix("")
    out = [base.with_name(base.name + "_buses.csv"), base.with_name(base.name + "_branches.csv"),
           base.with_name(base.name + "_summary.txt")]

    def write_table(target: Path, columns: list[tuple[str, str]],
                    rows: list[dict[str, Any]]) -> None:
        keys = [k for k, _label in columns]
        with open(target, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(keys)
            for r in rows:
                # None -> boş hücre; float -> str() en kısa tam gösterim (yuvarlama yok)
                writer.writerow(["" if r.get(k) is None else r[k] for k in keys])

    write_table(out[0], BUS_RESULT_COLUMNS, bus_result_rows(case, result))
    write_table(out[1], BRANCH_RESULT_COLUMNS, branch_result_rows(result))

    st = result.settings
    lines = [f"EE471 Load Flow Tool v{APP_VERSION} - results export",
             f"Case: {case.name or '-'}" + (f"  ({case.source_path})" if case.source_path else ""),
             f"Exported: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}", ""]
    if not result.converged:
        lines.append("*** NOT CONVERGED: these results are NOT valid. ***")
    if outdated:
        lines.append("*** OUTDATED: the case was modified after this solution; "
                     "solve again for valid results. ***")
    if not result.converged or outdated:
        lines.append("")
    if st is not None:
        lines.append(f"Settings: {st.method}, tolerance = {st.tolerance:g} pu, "
                     f"max. iterations = {st.max_iter}, flat start = {st.flat_start}, "
                     f"Q limits enforced = {st.enforce_q_limits}")
    lines += result_summary(case, result)
    if result.notes:
        lines += ["", "Notes:"]
        lines += [f"  [{NOTE_LABELS.get(kind, 'note')}] {text}" for kind, text in result.notes]
    lines += ["", "Files:", f"  {out[0].name}  (buses)", f"  {out[1].name}  (branches)"]
    out[2].write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def run_load_flow(case: Case, settings: SolverSettings,
                  progress: Callable[[int, float], None] | None = None
                  ) -> LoadFlowResult:
    """Arayüz ve komut satırının çağırdığı tek giriş noktası:
    doğrula -> çöz -> (yakınsadıysa) çözümü warm start için sakla."""
    errors, _warnings = validate_case(case)
    if errors:
        raise ValueError("The case has errors and cannot be solved:\n- " + "\n- ".join(errors))
    solver = SOLVERS[settings.method]
    t0 = time.perf_counter()
    result = solver(case, settings, progress)
    # süre, arayüzün iterasyonları loglamasını da içerir (kullanıcının beklediği süre)
    result.solve_time_s = time.perf_counter() - t0
    result.settings = settings
    result.message += f" Solve time: {result.solve_time_s:.3f} s."
    if result.converged:
        case.last_solution = {name: (float(v), math.radians(float(a))) for name, v, a
                              in zip(result.bus_names, result.vm_pu, result.va_deg)}
    return result


# =============================================================================
# MODULE 9 : KOMUT SATIRI VE TESTLER
# =============================================================================

def run_headless(path: str) -> int:
    """python loadflow_core.py vaka.json"""
    try:
        case = load_case(path)
    except ValueError as e:
        print(f"ERROR: {e}")
        return 2
    print(case_summary(case))
    errors, warnings = validate_case(case)
    for w in warnings:
        print(f"  [warning] {w}")
    for err in errors:
        print(f"  [ERROR]   {err}")
    if errors:
        return 1
    print("  Validation: no problems found.")
    check = check_ybus_against_reference(case)
    if check is not None:
        print(f"  Y-bus check vs. reference: max |dP| = {check[0]:.2e} MW, "
              f"max |dQ| = {check[1]:.2e} MVAr")
    result = run_load_flow(case, SolverSettings(),
                           progress=lambda it, err: print(f"  iter {it:2d}: max |mismatch| = {err:.3e} pu"))
    print(f"  {result.message}")
    for _kind, note in result.notes:
        print(f"  [note] {note}")
    if result.shown == "none":
        for line in result.diagnosis:
            print(f"  {line}")
        return 1
    print(f"  Total losses: P = {result.total_p_loss_mw:.4f} MW, "
          f"Q = {result.total_q_loss_mvar:.4f} MVAr")
    cmp = compare_with_reference(case, result)
    if cmp is not None and result.converged:
        print(f"  Reference: max |dV| = {cmp['dv_pu']:.2e} pu, max |dθ| = {cmp['dth_deg']:.2e} deg")
    return 0 if result.valid else 1


def run_tests(paths: list[str]) -> int:
    """TEST: verilen her vaka dosyasını yükleyip çözer ve sonucu dosyanın
    içindeki referans çözümle (Result_* bölümleri) karşılaştırır.

        python loadflow_core.py --test cases\\ieee300.json

    Karşılaştırılanlar ve kabul sınırları:
        her bara için |V|      : max fark < 1e-6 pu       (Result_Node.vm_pu)
        her bara için açı      : max fark < 1e-4 derece   (Result_Node.va_degree)
        toplam P ve Q kaybı    : fark < 1e-3 MW / MVAr    (Result_Line + Result_Transformer)
    Çözüm, referansla karşılaştırmanın anlamlı olması için sıkı bir toleransla
    (1e-8 pu) yapılır. Dosyada referans çözüm yoksa test atlanır.
    Başarısız dosya sayısını döndürür (0 = hepsi geçti).
    """
    failed = 0
    for p in paths:
        name = Path(p).name
        print(f"=== {name}")
        try:
            case = load_case(p)
            result = run_load_flow(case, SolverSettings(tolerance=1e-8))
        except ValueError as e:                     # dosya okunamadı / vaka hatalı
            print(f"[FAIL] {e}")
            failed += 1
            continue
        print(f"  {result.message}")
        cmp = compare_with_reference(case, result)
        if cmp is None:
            print("[SKIP] the file has no reference results (Result_Node) to compare with.")
            continue
        checks = [
            ("max |dV|     ", cmp["dv_pu"], 1e-6, "pu"),
            ("max |dθ|     ", cmp["dth_deg"], 1e-4, "deg"),
        ]
        if "dp_loss_mw" in cmp:
            checks += [("P loss diff  ", cmp["dp_loss_mw"], 1e-3, "MW"),
                       ("Q loss diff  ", cmp["dq_loss_mvar"], 1e-3, "MVAr")]
        ok = result.converged and all(value < limit for _l, value, limit, _u in checks)
        for label, value, limit, unit in checks:
            print(f"  {label}= {value:.2e} {unit}   (limit {limit:g})")
        if "p_loss_ref_mw" in cmp:
            print(f"  Losses: P = {result.total_p_loss_mw:.4f} MW (reference "
                  f"{cmp['p_loss_ref_mw']:.4f}), Q = {result.total_q_loss_mvar:.4f} MVAr "
                  f"(reference {cmp['q_loss_ref_mvar']:.4f})")
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: our solution "
              f"{'matches' if ok else 'does NOT match'} the reference solution in the file.")
        failed += 0 if ok else 1
    print(f"\n{failed} file(s) failed." if failed else "\nAll tests passed.")
    return failed


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--test":
        sys.exit(1 if run_tests(args[1:]) else 0)
    if len(args) == 1:
        sys.exit(run_headless(args[0]))
    print(__doc__)
