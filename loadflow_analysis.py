"""
EE471 Yük Akışı Aracı -- ANALİZ ARAÇLARI (v8)
=============================================

Çekirdeğin (loadflow_core.run_load_flow) ÜSTÜNE kurulu analizler. Burada yeni bir
çözücü yoktur: her analiz, vakayı değiştirip aynı Newton-Raphson'u tekrar tekrar
çalıştırır ve sonuçları toplar. Arayüzden bağımsızdır (tkinter import etmez).

    A : kritik noktalar     critical_points   -> neresi sınırına ne kadar yakın?
    B : yük taraması        load_sweep        -> P-V eğrisinin kararlı (üst) kolu
    C : N-1 arıza analizi   n1_analysis       -> tek eleman açılınca ne olur?
    D : senaryo kaydı       save_scenario     -> JSON + CSV'ler + scenarios.csv

B ve C, açık vakanın KOPYASINDA çalışır (_work_copy); kullanıcının vakası değişmez.
"""
from __future__ import annotations

import copy
import csv
import datetime
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import loadflow_core as core

NEAR_LOADING_PCT = 80.0       # bu yüklenmenin üstü "NEAR LIMIT" (turuncu)
NEAR_VOLTAGE_PU = 0.01        # gerilim limitine bundan az kaldıysa "NEAR LIMIT"

VIOLATION, AT_LIMIT, NEAR = "VIOLATION", "AT LIMIT", "NEAR LIMIT"


def _work_copy(case: core.Case) -> core.Case:
    """Analizlerin üzerinde çalıştığı kopya: tablolar derin kopyalanır, böylece
    yük ölçekleme ya da eleman açma kullanıcının vakasını değiştirmez."""
    return core.Case(tables=copy.deepcopy(case.tables), columns=case.columns,
                     source_path=case.source_path, last_solution=dict(case.last_solution))


# =============================================================================
# A : KRİTİK NOKTALAR
# =============================================================================
COMPONENT_COLUMNS = [
    ("kind", "Component"), ("name", "Name"), ("where", "Bus / from - to"),
    ("loading_pct", "Loading [%]"), ("status", "Status"), ("value", "Value"), ("limit", "Limit"),
    ("unit", "Unit"), ("margin", "Margin"),
]
VOLTAGE_COLUMNS = [
    ("bus", "Bus"), ("vm_pu", "|V| [pu]"), ("limit", "Nearest limit"),
    ("margin", "Margin [pu]"), ("status", "Status"),
]


def component_loading(case: core.Case, result: core.LoadFlowResult) -> list[dict[str, Any]]:
    """Hat, trafo, generatör ve slack'lerin limitlerine göre yüklenmesi, en kritik üstte.

        hat / trafo   : loading_pct (akım / max_i_ka, trafoda anma akımı; çekirdekte hesaplanır)
        P (üretim)    : P / Pmax
        Q (üretim)    : Q > 0 ise Q / Qmax,  Q < 0 ise Q / Qmin
    Margin = limite kalan pay (MW, MVAr ya da kA); NEGATİF ise limit aşılmıştır.
    Limit 0 olduğunda yüzde tanımsızdır (0'a bölme): Loading boş kalır, Margin'e bakılır.
    """
    rows: list[dict[str, Any]] = []

    def add(kind: str, name: str, where: str, pct: float | None, value: float,
            limit: float, margin: float, unit: str) -> None:
        tol = 1e-3 if unit != "kA" else 1e-9        # yuvarlama payı
        if margin < -tol:
            status = VIOLATION
        elif margin <= tol and not (kind.endswith(" P") and limit == 0):
            # P = Pmin = 0 olan generatör (senkron kompansatör) sınırda sayılmaz
            status = AT_LIMIT                       # ör. PV->PQ ile Qmax'a sabitlenmiş generatör
        elif pct is not None and pct >= NEAR_LOADING_PCT:
            status = NEAR
        else:
            status = ""
        rows.append({"kind": kind, "name": name, "where": where, "loading_pct": pct,
                     "value": value, "limit": limit, "margin": margin, "unit": unit,
                     "status": status, "_flag": status == VIOLATION,
                     "_near": status in (AT_LIMIT, NEAR)})

    for fl in result.branch_flows:
        if fl.loading_pct is None or fl.loading_pct <= 0:
            continue
        current = max(fl.i_from_ka, fl.i_to_ka)
        if fl.section == "Transformer":
            # iki sargının akımı farklı; MVA olarak göstermek daha anlaşılır
            rated = float(case.tables["Transformer"][fl.row]["sn_mva"])
            value, unit = rated * fl.loading_pct / 100, "MVA"
        else:
            rated, value, unit = current * 100 / fl.loading_pct, current, "kA"
        add(fl.section, fl.name, f"{fl.from_bus} - {fl.to_bus}", fl.loading_pct,
            value, rated, rated - value, unit)

    for g in core.generator_limits(case, result):
        label = "Slack" if g.is_slack else "Generator"
        for q, value, lo, hi, unit in (("P", g.p_mw, g.p_min, g.p_max, "MW"),
                                       ("Q", g.q_mvar, g.q_min, g.q_max, "MVAr")):
            if lo is None or hi is None:            # limit verilmemiş
                continue
            # sınır: önce aşılan taraf, aşım yoksa değerin işaretine göre ilgili taraf
            upper = value > hi or (value >= lo and value >= 0)
            limit = hi if upper else lo
            margin = hi - value if upper else value - lo
            pct = 100 * value / limit if limit != 0 and value / limit >= 0 else None
            if not upper and limit > 0:             # Q < Qmin, Qmin > 0: yüzde yanıltıcı olur
                pct = None
            add(f"{label} {q}", g.bus, g.bus, pct, value, limit, margin, unit)

    order = {VIOLATION: 0, AT_LIMIT: 1, NEAR: 2, "": 3}
    rows.sort(key=lambda r: (order[r["status"]], -(r["loading_pct"] or 0.0)))
    return rows


def voltage_margins(case: core.Case, result: core.LoadFlowResult) -> list[dict[str, Any]]:
    """Her enerjili baranın gerilim limitine kalan payı, en kritik üstte.
    margin = min(|V| - Vmin, Vmax - |V|); negatif = limit dışı. Gerilimde "yüzde
    yüklenme" anlamlı olmadığı için pay pu olarak verilir."""
    if result.shown == "none":
        return []
    limits = {r["name"]: (float(r["min_vm_pu"]), float(r["max_vm_pu"])) for r in case.tables["Node"]}
    rows: list[dict[str, Any]] = []
    for name, vm in zip(result.bus_names, result.vm_pu):
        lo, hi = limits[name]
        v = float(vm)
        low_side = v - lo <= hi - v
        margin = v - lo if low_side else hi - v
        if margin < -1e-9:
            status = VIOLATION + (" (low)" if low_side else " (high)")
        elif margin < NEAR_VOLTAGE_PU:
            status = NEAR + (" (low)" if low_side else " (high)")
        else:
            status = ""
        rows.append({"bus": name, "vm_pu": v, "limit": lo if low_side else hi, "margin": margin,
                     "status": status, "_flag": status.startswith(VIOLATION),
                     "_near": status.startswith(NEAR)})
    rows.sort(key=lambda r: r["margin"])
    return rows


def violation_set(case: core.Case, result: core.LoadFlowResult) -> dict[tuple[str, str], str]:
    """Bütün ihlaller: (tür, isim) -> kısa metin. İki durumun ihlallerini
    karşılaştırmak için anahtar kullanılır (N-1: arıza ile baz; tarama: ilk ortaya çıkış)."""
    out: dict[tuple[str, str], str] = {}
    for r in component_loading(case, result):
        if r["_flag"]:
            if r["unit"] in ("kA", "MVA"):
                text = f"{r['name']} overloaded ({r['loading_pct']:.0f}%)"
            else:
                text = f"{r['kind']} at {r['name']} outside limit ({r['value']:.1f} / {r['limit']:g} {r['unit']})"
            out[(r["kind"], r["name"])] = text
    for r in voltage_margins(case, result):
        if r["_flag"]:
            side = "low" if "low" in r["status"] else "high"
            out[(f"Voltage {side}", r["bus"])] = f"{r['bus']} voltage {side} ({r['vm_pu']:.3f} pu)"
    return out


def critical_summary(components: list[dict[str, Any]], voltages: list[dict[str, Any]]) -> list[str]:
    """Critical points sayfasının üstündeki satırlar: her türün en yüklüsü, en kritik baralar."""
    best: list[str] = []
    for kinds, label in ((("Line",), "line"), (("Transformer",), "transformer"),
                         (("Generator P", "Slack P"), "generation P"), (("Generator Q", "Slack Q"), "generation Q")):
        rows = [r for r in components if r["kind"] in kinds and r["loading_pct"] is not None]
        if rows:
            r = max(rows, key=lambda x: x["loading_pct"])
            best.append(f"{label}: {r['name']} {r['loading_pct']:.1f}%")
    lines = ["Most loaded  -  " + "   |   ".join(best) if best else "No loading limits in the data."]
    if voltages:
        lines.append("Closest to / beyond voltage limits  -  " + "   |   ".join(
            f"{r['bus']} {r['vm_pu']:.4f} pu (margin {r['margin']:+.4f})" for r in voltages[:4]))
    n_bad = sum(r["_flag"] for r in components) + sum(r["_flag"] for r in voltages)
    n_near = sum(r["_near"] for r in components) + sum(r["_near"] for r in voltages)
    lines.append(f"Violations: {n_bad}   |   Near / at limit: {n_near}   "
                 f"(near = loading ≥ {NEAR_LOADING_PCT:g}% or voltage margin < {NEAR_VOLTAGE_PU:g} pu)")
    return lines


# =============================================================================
# B : YÜK TARAMASI (P-V EĞRİSİNİN KARARLI KOLU)
# =============================================================================
MIN_STEP = 1e-3               # adım bunun altına inince burun noktası bulunmuş sayılır

EVENT_COLUMNS = [("factor", "Load x"), ("p_load_mw", "Load [MW]"), ("event", "First occurrence")]


@dataclass
class SweepPoint:
    """Taramada yakınsayan bir nokta."""
    factor: float                      # yük, taramanın başındaki değerin kaç katı
    p_load_mw: float                   # toplam yük [MW] (P-V eğrisinin yatay ekseni)
    vm: dict[str, float]               # bara -> |V| [pu]
    p_loss_mw: float
    q_loss_mvar: float
    slack_p_mw: float                  # slack'lerin toplamı
    slack_q_mvar: float
    pv_to_pq: int                      # Q limitinde olan (PV->PQ) bara sayısı
    violations: int


@dataclass
class SweepResult:
    points: list[SweepPoint]
    events: list[dict[str, Any]]       # limitlerin ilk aşıldığı noktalar (tarama sırasıyla)
    base_violations: int               # taramanın başında zaten var olan ihlaller
    at_nose: bool                      # True: çözüm bitti; False: en büyük çarpana ulaşıldı / durduruldu
    stop_text: str
    settings: core.SolverSettings
    scale_generators: bool
    weakest: list[str] = field(default_factory=list)   # son noktada |V|'si en düşükten başlayarak baralar


def _scaled(rows: list[dict[str, Any]], base: list[tuple[float, float]], factor: float) -> None:
    """Yükleri taramanın başındaki değerlerin factor katı yapar (P < 0 olanlar hariç)."""
    for row, (p, q) in zip(rows, base):
        if p >= 0:
            row["p_mw"], row["q_mvar"] = p * factor, q * factor


def load_sweep(case: core.Case, settings: core.SolverSettings, step: float = 0.05,
               max_factor: float = 5.0, scale_generators: bool = False,
               progress: Callable[[str], bool] | None = None) -> SweepResult:
    """Bütün yükleri adım adım artırıp her adımda yük akışını çözer.

    1. Yük = başlangıç x çarpan (P ve Q birlikte: güç faktörü sabit). Çarpan 1.0'dan
       başlar, step kadar artar.
    2. Her çözüm bir önceki yakınsayan noktadan başlar (warm start). Böylece çözüm,
       eğrinin üst (kararlı) kolunu sürekli olarak izler.
    3. Çözüm yakınsamazsa son iyi noktaya dönülür ve adım YARIYA indirilir. Adım
       MIN_STEP'in altına inince durulur: son yakınsayan nokta, burun noktasının
       (en büyük yüklenebilirlik) alttan yaklaşık değeridir.
    Alt (kararsız) kol çizilmez; burunda Jacobian tekilleştiği için normal
    Newton-Raphson oradan geçemez (bunun için continuation power flow gerekir).

    Artan yükü kim karşılar?
      scale_generators = False : tamamını slack.
      scale_generators = True  : generatörler P'lerini aynı oranda artırır ama
                                 Pmax'ta durur; kalan ve kayıplar slack'te.
    progress(metin) her adımda çağrılır; False döndürürse tarama durdurulur."""
    if step < MIN_STEP or max_factor <= 1:
        raise ValueError(f"Step must be at least {MIN_STEP:g} and the maximum multiplier larger than 1.")
    work = _work_copy(case)
    loads, gens = work.tables.get("Load", []), work.tables.get("Generator", [])
    base_loads = [(r["p_mw"], r["q_mvar"]) for r in loads]
    base_gens = [r["p_mw"] for r in gens]

    def solve(factor: float, flat: bool) -> core.LoadFlowResult:
        _scaled(loads, base_loads, factor)
        if scale_generators:
            for row, p0 in zip(gens, base_gens):
                if p0 > 0:                          # Pmax zaten aşılmışsa olduğu yerde kalır
                    cap = max(row["max_p_mw"], p0) if row["max_p_mw"] > 0 else math.inf
                    row["p_mw"] = min(p0 * factor, cap)
        return core.run_load_flow(work, core.SolverSettings(
            settings.method, settings.tolerance, settings.max_iter, flat, settings.enforce_q_limits))

    points: list[SweepPoint] = []
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def record(factor: float, result: core.LoadFlowResult) -> None:
        """Yakınsayan noktayı ve bu noktada İLK KEZ görülen ihlalleri kaydeder."""
        found = violation_set(work, result)
        n_violations = len(found)
        for bus, side in result.q_switched.items():
            found[("PV->PQ", bus)] = f"{bus}: generator reached {side} (PV→PQ), voltage no longer controlled"
        p_load = float(result.p_load_mw.sum())
        if points:                                  # başlangıçtakiler "yeni" değildir
            for key, text in found.items():
                if key not in seen:
                    events.append({"factor": factor, "p_load_mw": p_load, "event": text,
                                   "_near": key[0] == "PV->PQ", "_flag": key[0] != "PV->PQ"})
        seen.update(found)
        slacks = [i for i, t in enumerate(result.bus_types) if t == "slack"]
        points.append(SweepPoint(
            factor, p_load, dict(zip(result.bus_names, (float(v) for v in result.vm_pu))),
            result.total_p_loss_mw, result.total_q_loss_mvar,
            float(sum(result.p_inj_mw[i] + result.p_load_mw[i] for i in slacks)),
            float(sum(result.q_inj_mvar[i] + result.q_load_mvar[i] for i in slacks)),
            len(result.q_switched), n_violations))

    first = solve(1.0, flat=True)
    if not first.converged:                         # flat start olmadıysa son çözümden dene
        first = solve(1.0, flat=False)
    if not first.converged:
        raise ValueError("The case does not converge at the present load, so the sweep cannot start.\n"
                         + first.message)
    record(1.0, first)
    base_violations = points[0].violations

    factor, at_nose, failed_at = 1.0, False, 0.0
    stop_text = ""
    while factor < max_factor - 1e-9:
        trial = min(factor + step, max_factor)
        if progress is not None and not progress(f"Load x {trial:.4f}"):
            stop_text = f"Stopped by the user at load x {factor:.3f}."
            break
        result = solve(trial, flat=False)
        if result.converged:
            factor = trial
            record(factor, result)
        else:
            failed_at = trial
            step /= 2
            if step < MIN_STEP:
                at_nose = True
                break
    if at_nose:
        stop_text = (f"Last solvable load: x {factor:.3f} = {points[-1].p_load_mw:.1f} MW "
                     f"(no solution at x {failed_at:.3f}). Loadability margin: "
                     f"{points[-1].p_load_mw - points[0].p_load_mw:.1f} MW ({100 * (factor - 1):.1f}%).")
    elif not stop_text:
        stop_text = (f"The maximum multiplier x {max_factor:g} was reached and the case still converges; "
                     "increase it to find the limit.")
    weakest = sorted(points[-1].vm, key=points[-1].vm.__getitem__)
    return SweepResult(points, events, base_violations, at_nose, stop_text, settings,
                       scale_generators, weakest)


def sweep_summary(res: SweepResult) -> list[str]:
    """Tarama sayfasının üstündeki sonuç satırları."""
    violated = [e for e in res.events if e["_flag"]]
    lines = [res.stop_text]
    if violated:
        e = violated[0]
        lines.append(f"First NEW limit violation: x {e['factor']:.3f} = {e['p_load_mw']:.1f} MW  -  {e['event']}")
    else:
        lines.append("No new limit violation during the sweep.")
    if res.base_violations:
        lines[-1] += f"   ({res.base_violations} violation(s) already present at x 1.0)"
    last = res.points[-1]
    lines.append("Weakest buses at the last point: "
                 + ", ".join(f"{b} ({last.vm[b]:.3f} pu)" for b in res.weakest[:4])
                 + f"   |   Q limits: {'ON' if res.settings.enforce_q_limits else 'OFF'}"
                 + f"   |   Extra load supplied by: {'generators up to Pmax + slack' if res.scale_generators else 'slack only'}")
    return lines


def export_sweep_csv(res: SweepResult, path: str | Path) -> list[Path]:
    """<ad>.csv: her noktada yük, kayıp, slack ve BÜTÜN baraların |V|'si;
    <ad>_events.csv: limitlerin ilk aşıldığı yerler."""
    target = Path(path).with_suffix(".csv")
    events = target.with_name(target.stem + "_events.csv")
    buses = list(res.points[0].vm)
    with open(target, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["load_factor", "p_load_mw", "p_loss_mw", "q_loss_mvar", "slack_p_mw", "slack_q_mvar",
                    "pv_to_pq", "violations"] + [f"vm_pu {b}" for b in buses])
        for p in res.points:
            w.writerow([p.factor, p.p_load_mw, p.p_loss_mw, p.q_loss_mvar, p.slack_p_mw, p.slack_q_mvar,
                        p.pv_to_pq, p.violations] + [p.vm[b] for b in buses])
    _write_rows(events, EVENT_COLUMNS, res.events)
    return [target, events]


# =============================================================================
# C : N-1 ARIZA ANALİZİ
# =============================================================================
N1_COLUMNS = [
    ("rank", "#"), ("kind", "Outage"), ("name", "Name"), ("where", "Bus / from - to"),
    ("result", "Result"), ("new", "New viol."), ("lost_mw", "Lost [MW]"),
    ("max_loading", "Max load. [%]"), ("max_branch", "Most loaded"),
    ("vmin", "Min |V| [pu]"), ("vmin_bus", "At bus"), ("details", "New violations (compared with the base case)"),
]


@dataclass
class N1Result:
    rows: list[dict[str, Any]]
    base_violations: int
    settings: core.SolverSettings
    stopped: bool                      # kullanıcı durdurduysa liste eksiktir

    def summary(self) -> list[str]:
        bad = [r for r in self.rows if r["_flag"]]
        fails = sum(r["result"] == "NOT CONVERGED" for r in self.rows)
        lost = sum(r["lost_mw"] > 0 for r in self.rows)
        return [
            ("STOPPED - incomplete list.  " if self.stopped else "")
            + f"{len(self.rows)} single outages solved   |   Secure: {len(self.rows) - len(bad)}   |   "
            f"With problems: {len(bad)}   |   Not converged: {fails}   |   Load lost: {lost}",
            f"Base case has {self.base_violations} violation(s); only NEW ones are counted.   |   Q limits: "
            f"{'ON' if self.settings.enforce_q_limits else 'OFF'}   |   Order: not converged, "
            "lost load, number of new violations, max loading.",
        ]


def n1_analysis(case: core.Case, settings: core.SolverSettings,
                progress: Callable[[str], bool] | None = None) -> N1Result:
    """N-1: devredeki her hat, trafo ve generatör SIRAYLA tek başına açılır, yük
    akışı çözülür, eleman geri kapatılır.

    Baz durumda zaten olan ihlaller arızanın sonucu değildir; bu yüzden yalnız
    baz durumda OLMAYAN ihlaller sayılır (violation_set anahtarlarının farkı).
    Çözüm baz durumdan başlar (warm start), olmazsa flat start ile bir kez daha
    denenir. Bir baranın şebekeden kopması hata değildir: topoloji analizi o
    bölgeyi enerjisiz sayar ve kaybedilen yük raporlanır.
    Generatör açılınca eksik P'yi slack karşılar. ExternalGrid'ler açılmaz.
    progress(metin) False döndürürse analiz durdurulur."""
    work = _work_copy(case)

    def solve(flat: bool) -> core.LoadFlowResult:
        return core.run_load_flow(work, core.SolverSettings(
            settings.method, settings.tolerance, settings.max_iter, flat, settings.enforce_q_limits))

    base = solve(True)
    if not base.converged:
        base = solve(False)
    if not base.converged:
        raise ValueError("The base case does not converge, so outages cannot be compared with it.\n"
                         + base.message)
    base_violations = violation_set(work, base)
    base_solution = dict(work.last_solution)
    base_lost = base.topology.lost_p_mw if base.topology else 0.0

    outages = [(section, row) for section in ("Line", "Transformer", "Generator")
               for row in work.tables.get(section, []) if core.in_service(row)]
    rows: list[dict[str, Any]] = []
    stopped = False
    for count, (section, row) in enumerate(outages, 1):
        if progress is not None and not progress(f"Outage {count} / {len(outages)}: {row['name']}"):
            stopped = True
            break
        where = (row["node"] if section == "Generator" else f"{row['from_node']} - {row['to_node']}"
                 if section == "Line" else f"{row['hv_node']} - {row['lv_node']}")
        row["in_service"] = False
        try:
            work.last_solution = dict(base_solution)
            result = solve(False)
            if not result.converged:
                result = solve(True)
        finally:
            row["in_service"] = True                # hata olsa bile eleman geri kapanır
        out: dict[str, Any] = {"kind": section, "name": row["name"], "where": where, "new": None,
                               "max_loading": None, "max_branch": "", "vmin": None, "vmin_bus": ""}
        out["lost_mw"] = (result.topology.lost_p_mw if result.topology else 0.0) - base_lost
        if result.converged:
            new = {k: t for k, t in violation_set(work, result).items() if k not in base_violations}
            loaded = [f for f in result.branch_flows if f.loading_pct is not None]
            if loaded:
                top = max(loaded, key=lambda f: f.loading_pct or 0.0)
                out["max_loading"], out["max_branch"] = top.loading_pct, top.name
            low = int(result.vm_pu.argmin())
            out["vmin"], out["vmin_bus"] = float(result.vm_pu[low]), result.bus_names[low]
            out["new"] = len(new)
            out["result"] = "LOAD LOST" if out["lost_mw"] > 0 else "VIOLATIONS" if new else "OK"
            isolated = [b for b in (result.topology.off if result.topology else {})
                        if base.topology is None or b not in base.topology.off]
            out["details"] = "; ".join(([f"De-energized: {', '.join(isolated)}"] if isolated else [])
                                       + list(new.values()))
        else:
            out["result"] = "NOT CONVERGED"
            out["details"] = "No solution found (warm and flat start): possible voltage collapse."
        out["_flag"] = out["result"] != "OK"
        rows.append(out)

    rows.sort(key=lambda r: (r["result"] != "NOT CONVERGED", -r["lost_mw"], -(r["new"] or 0),
                             -(r["max_loading"] or 0.0)))
    for rank, r in enumerate(rows, 1):
        r["rank"] = rank
    return N1Result(rows, len(base_violations), settings, stopped)


# =============================================================================
# D : SENARYO KAYDI VE CSV
# =============================================================================
CHANGE_COLUMNS = [("section", "Section"), ("element", "Element"), ("field", "Field"),
                  ("original", "Original"), ("scenario", "Scenario")]


def _write_rows(path: Path, columns: list[tuple[str, str]], rows: list[dict[str, Any]]) -> None:
    """Dict listesini standart CSV olarak yazar (None -> boş hücre)."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([k for k, _label in columns])
        for r in rows:
            w.writerow(["" if r.get(k) is None else r[k] for k, _label in columns])


def export_n1_csv(res: N1Result, path: str | Path) -> Path:
    target = Path(path).with_suffix(".csv")
    _write_rows(target, N1_COLUMNS, res.rows)
    return target


def list_changes(case: core.Case) -> list[dict[str, Any]]:
    """Vakanın, açılan dosyadaki ilk halinden farkları (alan alan).
    Satırlar id ile eşleştirilir (isim değişse bile bulunur). Yük çarpanı tek satır
    yazılır; yalnız çarpan yüzünden değişen yükler ayrıca listelenmez."""
    rows: list[dict[str, Any]] = []

    def add(section: str, element: Any, field_name: str, old: Any, new: Any) -> None:
        rows.append({"section": section, "element": element, "field": field_name,
                     "original": old, "scenario": new})

    if case.load_scale != 1.0:
        add("Load", "all loads with P >= 0", "load multiplier", 1.0, case.load_scale)
    for section in case.sections():
        def keyed(table: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
            return {r.get("id", i): r for i, r in enumerate(table)}
        old_rows = keyed(case.original_tables.get(section, []))
        new_rows = keyed(case.tables[section])
        for key, new in new_rows.items():
            label = new.get("name", key)
            if key not in old_rows:
                values = ", ".join(f"{k}={v}" for k, v in new.items() if k not in ("id", "name"))
                add(section, label, "ADDED", "", values)
                continue
            old = old_rows[key]
            for name, value in new.items():
                before = old.get(name)
                if value == before:
                    continue
                if (section == "Load" and name in ("p_mw", "q_mvar") and before is not None
                        and old["p_mw"] >= 0
                        and math.isclose(value, before * case.load_scale, rel_tol=1e-9)):
                    continue                        # yalnız çarpan yüzünden
                add(section, label, name, before, value)
        for key, old in old_rows.items():
            if key not in new_rows:
                add(section, old.get("name", key), "DELETED", "", "")
    return rows


SCENARIO_FIELDS = [
    "scenario", "saved_at", "source_file", "converged", "q_limits_enforced", "flat_start", "load_multiplier",
    "changes", "p_load_mw", "q_load_mvar", "p_gen_mw", "q_gen_mvar", "p_loss_mw", "q_loss_mvar",
    "slack_p_mw", "slack_q_mvar", "vmin_pu", "vmin_bus", "vmax_pu", "vmax_bus", "voltage_violations",
    "max_line_loading_pct", "max_line", "max_trafo_loading_pct", "max_trafo", "overloaded_branches",
    "generator_limit_violations", "pv_to_pq", "deenergized_buses", "lost_load_mw", "message",
]


def scenario_row(name: str, case: core.Case, result: core.LoadFlowResult) -> dict[str, Any]:
    """scenarios.csv'nin bir satırı. Yakınsamayan senaryoda sayısal sonuçlar BOŞ
    bırakılır (geçersiz sayı tabloya girmesin), sebebi message sütunundadır."""
    st = result.settings or core.SolverSettings()
    topo = result.topology
    row: dict[str, Any] = {
        "scenario": name, "saved_at": f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}",
        "source_file": Path(case.source_path).name if case.source_path else "",
        "converged": result.converged, "q_limits_enforced": st.enforce_q_limits, "flat_start": st.flat_start,
        "load_multiplier": case.load_scale, "changes": len(list_changes(case)),
        "deenergized_buses": len(topo.off) if topo else 0,
        "lost_load_mw": topo.lost_p_mw if topo else 0.0, "message": result.message,
    }
    if not result.converged:
        return row
    components, voltages = component_loading(case, result), voltage_margins(case, result)
    gen = [i for i, t in enumerate(result.bus_types) if core.is_generator_type(t)]
    slack = [i for i, t in enumerate(result.bus_types) if t == "slack"]
    p, q = result.p_inj_mw + result.p_load_mw, result.q_inj_mvar + result.q_load_mvar
    lo, hi = int(result.vm_pu.argmin()), int(result.vm_pu.argmax())
    row.update({
        "p_load_mw": float(result.p_load_mw.sum()), "q_load_mvar": float(result.q_load_mvar.sum()),
        "p_gen_mw": float(p[gen].sum()), "q_gen_mvar": float(q[gen].sum()),
        "p_loss_mw": result.total_p_loss_mw, "q_loss_mvar": result.total_q_loss_mvar,
        "slack_p_mw": float(p[slack].sum()), "slack_q_mvar": float(q[slack].sum()),
        "vmin_pu": float(result.vm_pu[lo]), "vmin_bus": result.bus_names[lo],
        "vmax_pu": float(result.vm_pu[hi]), "vmax_bus": result.bus_names[hi],
        "voltage_violations": sum(r["_flag"] for r in voltages),
        "overloaded_branches": sum(r["_flag"] for r in components if r["kind"] in ("Line", "Transformer")),
        "generator_limit_violations": sum(r["_flag"] for r in components
                                          if r["kind"] not in ("Line", "Transformer")),
        "pv_to_pq": len(result.q_switched),
    })
    for kind, key in (("Line", "line"), ("Transformer", "trafo")):
        rows = [r for r in components if r["kind"] == kind]
        if rows:
            top = max(rows, key=lambda r: r["loading_pct"])
            row[f"max_{key}_loading_pct"], row[f"max_{key}"] = top["loading_pct"], top["name"]
    return row


def safe_name(name: str) -> str:
    """Senaryo adını dosya adı olarak kullanılabilir yapar (Windows'ta yasak karakterler)."""
    return re.sub(r"[^\w\-+.,%() ]+", "_", name).strip(" ._")


def save_scenario(case: core.Case, result: core.LoadFlowResult, name: str, root: str | Path) -> Path:
    """Senaryoyu root/<ad>/ klasörüne yazar ve root/scenarios.csv'ye bir satır ekler:
        <ad>.json            değiştirilmiş vaka (programda tekrar açılabilir)
        <ad>_buses / _branches.csv, <ad>_summary.txt     sonuçlar
        <ad>_critical.csv    limitlere göre yüklenmeler   <ad>_voltages.csv  gerilim payları
        <ad>_changes.csv     açılan dosyaya göre yapılan değişiklikler
    Aynı ad tekrar kaydedilirse klasördeki dosyalar ve tablodaki satır yenilenir."""
    name = safe_name(name)
    if not name:
        raise ValueError("The scenario name must contain at least one letter or digit.")
    folder = Path(root) / name
    folder.mkdir(parents=True, exist_ok=True)
    core.write_case_json(case, folder / f"{name}.json")
    core.export_results_csv(case, result, folder / name)
    _write_rows(folder / f"{name}_critical.csv", COMPONENT_COLUMNS, component_loading(case, result))
    _write_rows(folder / f"{name}_voltages.csv", VOLTAGE_COLUMNS, voltage_margins(case, result))
    _write_rows(folder / f"{name}_changes.csv", CHANGE_COLUMNS, list_changes(case))

    table = Path(root) / "scenarios.csv"
    rows: list[dict[str, Any]] = []
    if table.exists():
        with open(table, newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r.get("scenario") != name]
    rows.append(scenario_row(name, case, result))
    _write_rows(table, [(k, k) for k in SCENARIO_FIELDS], rows)
    return folder
