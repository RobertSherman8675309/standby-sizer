#!/usr/bin/env python3
"""
Standby Sizer — a deterministic standby-generator load calc + sizing engine.
Built by GENERasic (generasic.com). Open source, MIT. No vendor portal, no black box.

Generator sizing is engineering math, not a manufacturer secret. This tool models the
five phases (steady-state aggregation, motor-start skVA, transient voltage dip, step
loading, environmental/harmonic derate) from published standards.

METHOD & SOURCES (every constant traces to one — see README / NEMA_and_method):
  - NEMA locked-rotor code table A–V (kVA/hp): NEMA MG-1 §10.37.2 / NEC Table 430.7(B).
  - skVA (locked-rotor start) method, running-kVA≈HP, 3ph kVA@0.8PF, soft-starter &
    VFD reduction factors, harmonic upsizing 1.4×/2.0×: Generac "Basic Sizing" white paper.
    VFD = size to the DRIVE's running kVA × harmonic factor; VFD motors add NO start surge.
  - Continuous-load 125% multiplier: NEC 210.19(A)/215.3/220.
  - Altitude derate ~3.5%/1000 ft above 1000 ft (naturally aspirated); temp derate: ISO 8528.
  - First-order voltage-dip model %VD = X''d·r/(1+X''d·r): salient-pole approximation
    (IEEE 399 family). ⚠ ESTIMATE — the authoritative number is the genset's published
    max-starting-kVA-at-%dip curve.

⚠ DISCLAIMER: This is a FIRST-ORDER ESTIMATING tool for engineers and technicians. It is
NOT a stamped engineering design and does NOT replace a licensed Professional Engineer or
the manufacturer's transient/harmonic sizing software. Verify every result before you
purchase, install, or connect any equipment. Not affiliated with or endorsed by any
generator or motor manufacturer, NEMA, or the NFPA/NEC. Provided AS-IS, no warranty.
"""
from __future__ import annotations
import json, math, sys, argparse
from dataclasses import dataclass, field

SQRT3 = math.sqrt(3.0)

BANNER = r"""
  ┌───────────────────────────────────────────────────────────────┐
  │   S T A N D B Y   S I Z E R                                     │
  │   deterministic genset load calc  ·  NEC 220 · NEMA MG-1 · IEEE 399
  │   built by GENERasic  ·  generasic.com                         │
  └───────────────────────────────────────────────────────────────┘"""

DISCLAIMER = (
    "DISCLAIMER: first-order ESTIMATE for engineers/technicians — NOT a stamped design.\n"
    "Verify with a licensed PE or the manufacturer's software before buying/installing.\n"
    "Not affiliated with any manufacturer, NEMA, or NEC. AS-IS, no warranty.  © GENERasic")

# NEMA MG-1 §10.37.2 / NEC 430.7(B) — locked-rotor kVA per HP (max of each band).
# "Use the higher value" for conservative sizing (Generac white paper).
NEMA_CODE_KVA_PER_HP = {
    "A": 3.15, "B": 3.55, "C": 4.0, "D": 4.5, "E": 5.0, "F": 5.6, "G": 6.3,
    "H": 7.1, "J": 8.0, "K": 9.0, "L": 10.0, "M": 11.2, "N": 12.5, "P": 14.0,
    "R": 16.0, "S": 18.0, "T": 20.0, "U": 22.4, "V": 25.0,  # V = 22.4+; 25 conservative
}
# Rule-of-thumb inrush multiples (× running) when NO code letter / LRA given (white paper).
INRUSH_FALLBACK = {1: 5.0, 3: 8.0}   # 1ph 3-5×, 3ph 7-12× → conservative mid/high
WYE_DELTA_FACTOR = 0.33              # wye-delta starts at ~1/3 line current
HARMONIC_FACTOR = {"6pulse": 2.0, "pwm": 1.4, "filtered": 1.4}  # × VFD running kW/kVA
CONTINUOUS_MULT = 1.25               # NEC continuous load (>3 h)

DEFAULT = dict(
    xdpp=0.15,            # alternator subtransient reactance (standard salient-pole)
    dip_limit=0.30,       # allowable transient voltage dip (fraction). 0.20 for sensitive.
    loading_target=0.80,  # size so running load ≈ 80% of rating (70-85% optimum)
    min_load_frac=0.30,   # running must be ≥30% of rating (anti wet-stack)
    site_alt_ft=0.0, alt_ref_ft=1000.0, alt_derate_per_1000=0.035,
    amb_temp_c=25.0, temp_ref_c=25.0, temp_derate_per_c=0.003,  # ~1.5%/5°C above ref
)


def running_kva_kw(ld: dict) -> tuple[float, float]:
    """Running kVA and kW for one unit of a load (before qty/continuous)."""
    ph = int(ld.get("phase", 1)); V = float(ld.get("voltage", 240))
    pf = float(ld.get("pf", 0.8 if ph == 3 else 1.0))
    if ld.get("running_kw") is not None:
        kw = float(ld["running_kw"]); return (kw / pf if pf else kw, kw)
    if ld.get("fla") is not None:                      # nameplate full-load amps — best
        kva = (SQRT3 if ph == 3 else 1.0) * V * float(ld["fla"]) / 1000.0
        return kva, kva * pf
    if ld.get("hp") is not None:                       # running kVA ≈ HP (white paper approx)
        kva = float(ld["hp"]); return kva, kva * pf
    if ld.get("kva") is not None:
        kva = float(ld["kva"]); return kva, kva * pf
    raise ValueError(f"load '{ld.get('name')}' needs one of: running_kw, fla, hp, kva")


def start_skva(ld: dict, run_kva: float) -> tuple[float, str]:
    """Locked-rotor start kVA for one unit, after the start-method reduction."""
    typ = ld.get("type", "resistive")
    if typ in ("resistive", "lighting"):
        return 0.0, "resistive: no start surge"
    if typ == "vfd":
        return 0.0, "VFD: no motor start surge (drive is the load; harmonic-sized in run)"
    ph = int(ld.get("phase", 1)); V = float(ld.get("voltage", 240))
    # DOL locked-rotor skVA
    note = ""
    if ld.get("lra") is not None:                      # nameplate LRA — best
        dol = (SQRT3 if ph == 3 else 1.0) * V * float(ld["lra"]) / 1000.0; note = "LRA"
    elif ld.get("code_letter") and ld.get("hp") is not None:
        k = NEMA_CODE_KVA_PER_HP[ld["code_letter"].upper()]
        dol = float(ld["hp"]) * k; note = f"code {ld['code_letter'].upper()}={k}kVA/hp"
    else:
        dol = run_kva * INRUSH_FALLBACK[ph]; note = f"⚠ROUGH {INRUSH_FALLBACK[ph]}×run (no code/LRA)"
    # start-method reduction
    m = ld.get("start_method", "DOL"); mult = 1.0
    if m in ("soft_at", "autotransformer"):
        tap = float(ld.get("start_param", 0.65)); mult = tap          # 80/65/50% tap → ×tap
        note += f"; autoXfmr tap {tap:.0%} → ×{mult:.2f}"
    elif m in ("soft_ss", "solid_state"):
        cl = float(ld.get("start_param", 300)); mult = min(1.0, cl / 600.0)  # 600%=×1, 300%=×.5, 150%=×.25
        note += f"; solid-state {cl:.0f}% → ×{mult:.2f}"
    elif m in ("wye_delta", "star_delta"):
        mult = WYE_DELTA_FACTOR; note += f"; wye-delta ×{mult:.2f}"
    return dol * mult, note


@dataclass
class Result:
    running_kw: float = 0.0
    running_kva: float = 0.0
    steps: dict = field(default_factory=dict)      # step -> {online_kva, start_skva, peak_kva}
    governing_step: int = 0
    peak_transient_kva: float = 0.0
    min_alt_kva_for_dip: float = 0.0
    est_dip_at_size: float = 0.0
    required_size_kva: float = 0.0
    required_size_kw: float = 0.0
    derate_factor: float = 1.0
    warnings: list = field(default_factory=list)
    per_load: list = field(default_factory=list)


def size(loads: list[dict], cfg: dict | None = None) -> Result:
    c = {**DEFAULT, **(cfg or {})}
    r = Result()
    harmonic_kw = 0.0
    # ---- Phase 1: steady-state aggregation + per-load expansion ----
    for ld in loads:
        qty = int(ld.get("qty", 1))
        rkva, rkw = running_kva_kw(ld)
        cont = CONTINUOUS_MULT if ld.get("continuous") else 1.0
        skva, snote = start_skva(ld, rkva)
        # VFD/nonlinear harmonic upsizing on the running side
        if ld.get("type") == "vfd" or ld.get("nonlinear"):
            hf = HARMONIC_FACTOR.get(str(ld.get("vfd_type", "pwm")), 1.4)
            rkw_eff = rkw * hf; rkva_eff = rkva * hf
            harmonic_kw += rkw * qty
            snote += f"; harmonic ×{hf}"
        else:
            rkw_eff, rkva_eff = rkw, rkva
        r.running_kw += rkw_eff * cont * qty
        r.running_kva += rkva_eff * cont * qty
        r.per_load.append(dict(name=ld.get("name"), qty=qty, run_kva=round(rkva, 1),
                               run_kw=round(rkw, 1), start_skva=round(skva, 1),
                               step=int(ld.get("step", 1)), note=snote))
    # ---- Phase 4: step loading. Worst step = running kVA already online + this step's starts ----
    by_step: dict[int, list] = {}
    for pl in r.per_load:
        by_step.setdefault(pl["step"], []).append(pl)
    online = 0.0
    for step in sorted(by_step):
        step_start = sum(pl["start_skva"] * pl["qty"] for pl in by_step[step])
        # running kVA of THIS step's loads (they're running once started)
        step_run = sum(pl["run_kva"] * pl["qty"] for pl in by_step[step])
        peak = online + step_start          # transient peak during this step's inrush
        r.steps[step] = dict(online_kva=round(online, 1), start_skva=round(step_start, 1),
                             peak_kva=round(peak, 1))
        if peak > r.peak_transient_kva:
            r.peak_transient_kva = peak; r.governing_step = step
        online += step_run
    # ---- Phase 3: min alternator kVA to hold the dip limit on the worst step ----
    d = c["dip_limit"]; x = c["xdpp"]
    # %VD = x·r/(1+x·r), r=skVA/genkVA  →  genkVA_min = x·skVA·(1-d)/d
    r.min_alt_kva_for_dip = x * r.peak_transient_kva * (1 - d) / d if d > 0 else float("inf")
    # ---- Phase 5: derating → required nameplate ----
    alt_der = max(0.0, (c["site_alt_ft"] - c["alt_ref_ft"]) / 1000.0) * c["alt_derate_per_1000"]
    tmp_der = max(0.0, c["amb_temp_c"] - c["temp_ref_c"]) * c["temp_derate_per_c"]
    r.derate_factor = max(0.05, 1.0 - alt_der - tmp_der)
    # governing kVA = larger of (running/loading-target) and (dip requirement), then de-rate up
    gov = max(r.running_kva / c["loading_target"], r.min_alt_kva_for_dip)
    r.required_size_kva = gov / r.derate_factor
    r.required_size_kw = r.required_size_kva * 0.8          # 3ph genset @0.8PF
    # estimated dip if you bought exactly required_size_kva
    rr = r.peak_transient_kva / r.required_size_kva if r.required_size_kva else 0
    r.est_dip_at_size = x * rr / (1 + x * rr)
    # ---- warnings ----
    if r.running_kva < r.min_load_frac_kva(c):
        r.warnings.append(f"WET-STACK RISK: running {r.running_kva:.0f} kVA < 30% of size "
                          f"{r.required_size_kva:.0f} kVA — genset lightly loaded; consider smaller/step control.")
    if harmonic_kw > 0.25 * (r.running_kw or 1):
        r.warnings.append(f"HARMONICS: nonlinear ≈{harmonic_kw:.0f} kW >25% of load — alternator upsized "
                          f"(1.4–2.0×); verify THD ≤15% with the genset's reactance.")
    rough = [pl["name"] for pl in r.per_load if "ROUGH" in pl["note"]]
    if rough:
        r.warnings.append(f"ESTIMATED START: {rough} sized by rule-of-thumb inrush — get NEMA code / LRA to firm.")
    r.warnings.append("Voltage-dip figure is a FIRST-ORDER estimate (X''d model). Confirm against the "
                      "chosen genset's published motor-starting curve before committing.")
    return r


def _min_load_frac_kva(self, c):  # helper attached below
    return c["min_load_frac"] * self.required_size_kva
Result.min_load_frac_kva = _min_load_frac_kva


def report(r: Result, cfg: dict | None = None) -> str:
    c = {**DEFAULT, **(cfg or {})}
    L = []
    L.append(BANNER)
    L.append("="*70); L.append("GENERATOR SIZING REPORT"); L.append("="*70)
    L.append(f"Running load        : {r.running_kw:8.1f} kW   {r.running_kva:8.1f} kVA  (incl. 125% continuous)")
    L.append(f"Worst starting step : step {r.governing_step}  → peak transient {r.peak_transient_kva:.0f} kVA")
    for s, v in sorted(r.steps.items()):
        L.append(f"    step {s}: {v['online_kva']:7.0f} kVA online + {v['start_skva']:7.0f} kVA start = {v['peak_kva']:7.0f} kVA peak")
    L.append(f"Dip limit           : {c['dip_limit']:.0%}   (X''d={c['xdpp']})")
    L.append(f"Min alternator (dip): {r.min_alt_kva_for_dip:8.1f} kVA")
    L.append(f"Derate factor       : {r.derate_factor:.3f}  (alt {c['site_alt_ft']:.0f}ft / {c['amb_temp_c']:.0f}°C)")
    L.append("-"*70)
    L.append(f">> REQUIRED GENSET  : {r.required_size_kw:8.1f} kW   {r.required_size_kva:8.1f} kVA (3ph @0.8PF)")
    L.append(f"   est. dip at size : {r.est_dip_at_size:.1%}   running = {r.running_kva/r.required_size_kva:.0%} of rating")
    L.append("-"*70)
    for pl in r.per_load:
        L.append(f"   · {pl['name']:<26} run {pl['run_kva']:6.1f} kVA  start {pl['start_skva']:6.0f} kVA  step{pl['step']}  [{pl['note']}]")
    if r.warnings:
        L.append("-"*70); L.append("WARNINGS:")
        for w in r.warnings: L.append("  ⚠ " + w)
    L.append("="*70); L.append(DISCLAIMER)
    return "\n".join(L)


def selfcheck():
    """Validate against the Generac white paper worked example + formula sanity."""
    ok = True
    # 100 hp, NEMA Code G, 3ph → skVA ≈ 630, running kVA ≈ 100 (white paper).
    ld = {"name": "wp_100hp_G", "type": "motor", "phase": 3, "voltage": 460,
          "hp": 100, "code_letter": "G", "start_method": "DOL"}
    rk, _ = running_kva_kw(ld); sk, _ = start_skva(ld, rk)
    assert abs(sk - 630) < 1, f"skVA {sk} != 630"; assert abs(rk - 100) < 1, f"run {rk} != 100"
    print(f"✓ white-paper 100hp Code G: start {sk:.0f} skVA, run {rk:.0f} kVA (expected 630 / 100)")
    # solid-state soft start 300% → 50% reduction → 315 skVA
    ld2 = {**ld, "start_method": "soft_ss", "start_param": 300}
    sk2, _ = start_skva(ld2, rk); assert abs(sk2 - 315) < 1, sk2
    print(f"✓ solid-state 300% current limit: {sk2:.0f} skVA (expected 315)")
    # voltage-dip formula round-trip: size for 20% dip then recompute dip == 20%
    x, d, skva = 0.15, 0.20, 630.0
    genkva = x * skva * (1 - d) / d; rr = skva / genkva; dip = x*rr/(1+x*rr)
    assert abs(dip - d) < 1e-6, dip
    print(f"✓ dip model round-trip: {genkva:.0f} kVA alt @X''d={x} → {dip:.1%} dip (target {d:.0%})")
    print("ALL CHECKS PASSED"); return ok


def main():
    ap = argparse.ArgumentParser(description="Deterministic generator load calc + sizing.")
    ap.add_argument("loads", nargs="?", help="JSON file: {loads:[...], config:{...}} or [ ... ]")
    ap.add_argument("--selfcheck", action="store_true")
    a = ap.parse_args()
    if a.selfcheck: selfcheck(); return
    if not a.loads:
        print("usage: generator_sizer.py loads.json   |   --selfcheck", file=sys.stderr); sys.exit(2)
    data = json.load(open(a.loads))
    loads = data["loads"] if isinstance(data, dict) else data
    cfg = data.get("config") if isinstance(data, dict) else None
    print(report(size(loads, cfg), cfg))


if __name__ == "__main__":
    main()
