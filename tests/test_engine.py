"""Tests for the netlist-agnostic SPICE PUF simulator engine across all readout modes."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pypuf.io

V3_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V3_DIR))

from simulate import CustomSpicePUF, _shift_model_card_text, prepare_corner_netlists, run_pvt_grid, sanitize_netlist


def test_sanitize_strips_standalone_control_and_resolves_include() -> None:
    raw = """* Standalone deck
.include "models/tsmc_180nm.lib"
Vdd vdd 0 1.8
.temp 27
.tran 10p 5n
+ uic
.control
run
print v(out)
.endc
.end
"""
    cleaned = sanitize_netlist(raw, V3_DIR)
    assert ".tran" not in cleaned.lower()
    assert ".control" not in cleaned.lower()
    assert ".temp" not in cleaned.lower()
    assert ".end" not in cleaned.lower()
    assert str((V3_DIR / "models" / "tsmc_180nm.lib").resolve()) in cleaned


def _base_cfg(readout: dict, n_bits: int = 4, tran_end_ns: float = 2.0) -> dict:
    return {
        "n_bits": n_bits,
        "vdd": 1.8,
        "temp": 27.0,
        "tran_step_ps": 10.0,
        "tran_end_ns": tran_end_ns,
        "challenge": {"mode": "dc_nodes", "node_prefix": "c", "auto_inject": True},
        "mismatch": {"params": [{"prefix": "dv", "count": 2, "mean": 0.0, "std": 0.05}]},
        "readout": readout,
        "backend": "auto",
        "workers": 2,
    }


def test_voltage_and_diff_voltage_readouts() -> None:
    cir_voltage = """
Vdd vdd 0 DC {VDD}
Bout puf_out 0 V = 0.5*{VDD} + (v(c0) - 0.5*{VDD})*0.5 + dv0
"""
    cfg_v = _base_cfg({"mode": "voltage", "node": "puf_out"})
    puf_v = CustomSpicePUF(cfg_v, sanitize_netlist(cir_voltage, V3_DIR), seed=1)
    challenges = pypuf.io.random_inputs(n=4, N=6, seed=3)
    res_v = puf_v.eval(challenges)
    assert res_v.dtype == np.int8
    assert res_v.shape == (6, 1)
    assert set(np.unique(res_v).tolist()).issubset({-1, 1})

    cir_diff = """
Vdd vdd 0 DC {VDD}
Bq  q  0 V = 0.9 + (v(c0) - 0.9)*0.2
Bqb qb 0 V = 0.9 - (v(c0) - 0.9)*0.2
"""
    cfg_d = _base_cfg({"mode": "diff_voltage", "node_pos": "q", "node_neg": "qb"})
    puf_d = CustomSpicePUF(cfg_d, sanitize_netlist(cir_diff, V3_DIR), seed=1)
    # c_pypuf = -1 -> c0_01 = 1 -> V(c0)=1.8 -> q > qb -> +1
    # c_pypuf = +1 -> c0_01 = 0 -> V(c0)=0.0 -> q < qb -> -1
    c_test = np.array([[-1, 1, 1, 1], [1, 1, 1, 1]], dtype=np.int8)
    assert puf_d.eval(c_test).flatten().tolist() == [1, -1]


def test_freq_compare_readout_on_tsmc180_ring_oscillators() -> None:
    ro_cir = """
.include "models/tsmc_180nm.lib"
.subckt inv vin vout vdd vss wn=360n wp=720n
Mp vout vin vdd vdd CMOSP w={wp} l=180n
Mn vout vin vss vss CMOSN w={wn} l=180n
.ends inv
.subckt nand2 a b vout vdd vss
Mp1 vout a vdd vdd CMOSP w=720n l=180n
Mp2 vout b vdd vdd CMOSP w=720n l=180n
Mn1 vout a m vss CMOSN w=720n l=180n
Mn2 m b vss vss CMOSN w=720n l=180n
.ends nand2
.subckt ro5 en out vdd vss wn=360n wp=720n
Xn en out n1 vdd vss nand2
X1 n1 n2 vdd vss inv wn={wn} wp={wp}
X2 n2 n3 vdd vss inv wn={wn} wp={wp}
X3 n3 n4 vdd vss inv wn={wn} wp={wp}
X4 n4 out vdd vss inv wn={wn} wp={wp}
.ends ro5

Vdd vdd 0 DC {VDD}
Ven en 0 PULSE(0 {VDD} 0.1n 0.02n 0.02n 10n 20n)
Xro_a en ro_a vdd 0 ro5 wn=360n wp=720n
Xro_b en ro_b vdd 0 ro5 wn=360n wp=720n
Ca ro_a 0 {cap_a}
Cb ro_b 0 {cap_b}
"""
    cfg = _base_cfg({"mode": "freq_compare", "node_a": "ro_a", "node_b": "ro_b", "settle_ns": 0.3}, n_bits=2, tran_end_ns=4.0)
    cfg["mismatch"] = {"params": [
        {"prefix": "cap_a", "count": 1, "indexed": False, "mean": 2e-15, "std": 0.0},
        {"prefix": "cap_b", "count": 1, "indexed": False, "mean": 20e-15, "std": 0.0},
    ]}
    puf_a_faster = CustomSpicePUF(cfg, sanitize_netlist(ro_cir, V3_DIR), seed=1)
    bit_a, diag_a = puf_a_faster.eval_with_diagnostics(np.array([0, 1], dtype=np.int8))
    assert bit_a == 1
    assert diag_a["freq(ro_a)_hz"] > diag_a["freq(ro_b)_hz"]

    cfg["mismatch"] = {"params": [
        {"prefix": "cap_a", "count": 1, "indexed": False, "mean": 20e-15, "std": 0.0},
        {"prefix": "cap_b", "count": 1, "indexed": False, "mean": 2e-15, "std": 0.0},
    ]}
    puf_b_faster = CustomSpicePUF(cfg, sanitize_netlist(ro_cir, V3_DIR), seed=1)
    bit_b, diag_b = puf_b_faster.eval_with_diagnostics(np.array([0, 1], dtype=np.int8))
    assert bit_b == -1
    assert diag_b["freq(ro_a)_hz"] < diag_b["freq(ro_b)_hz"]


def test_shared_and_subprocess_parity() -> None:
    cir = """
Vdd vdd 0 DC {VDD}
Bout puf_out 0 V = 0.5*{VDD} + (v(c0) - 0.5*{VDD})*0.5
"""
    san = sanitize_netlist(cir, V3_DIR)
    ch = pypuf.io.random_inputs(n=4, N=4, seed=9)

    cfg_sh = _base_cfg({"mode": "voltage", "node": "puf_out"})
    cfg_sh["backend"] = "shared"
    cfg_sh["workers"] = 1

    cfg_sub = _base_cfg({"mode": "voltage", "node": "puf_out"})
    cfg_sub["backend"] = "subprocess"
    cfg_sub["workers"] = 1

    assert np.array_equal(CustomSpicePUF(cfg_sh, san, seed=1).eval(ch), CustomSpicePUF(cfg_sub, san, seed=1).eval(ch))


def test_pvt_grid_45_corners(tmp_path: Path) -> None:
    sample_lib = """
.MODEL CMOSN NMOS ( LEVEL = 8
+ VTH0 = 0.3823463 U0 = 280.633249 PVTH0 = -1.192722E-3 PU0 = 6.3268729 )
.MODEL CMOSP PMOS ( LEVEL = 8
+ VTH0 = -0.3938813 U0 = 115.6852975 PVTH0 = 1.888482E-3 PU0 = -1.1105313 )
"""
    shifted = _shift_model_card_text(sample_lib, nmos_dvth0=0.045, pmos_dvth0=-0.045, nmos_u0_scale=0.9, pmos_u0_scale=1.1)
    assert "PVTH0 = -1.192722E-3" in shifted
    assert "PU0 = 6.3268729" in shifted
    assert "PVTH0 = 1.888482E-3" in shifted
    assert "PU0 = -1.1105313" in shifted
    assert "0.4273463" in shifted  # NMOS VTH0 0.3823463 + 0.045
    assert "-0.4388813" in shifted  # PMOS VTH0 -0.3938813 - 0.045

    cir = f"""
.include "{V3_DIR / 'models' / 'tsmc_180nm.lib'}"
Vdd vdd 0 DC {{VDD}}
Bout puf_out 0 V = 0.5*{{VDD}} + {{dv0}}*5.0 + (v(c0) - 0.5*{{VDD}})*0.4
"""
    san = sanitize_netlist(cir, tmp_path)
    cfg = _base_cfg({"mode": "voltage", "node": "puf_out"})
    cfg["backend"] = "shared"
    cfg["workers"] = 1
    cfg["mismatch"] = {"params": [{"prefix": "dv", "count": 1, "indexed": True, "mean": 0.0, "std": 0.05}]}
    cfg["evaluation"] = {
        "chip_seed": 1,
        "challenge_seed": 1,
        "pvt_grid": {
            "enabled": True,
            "num_chips": 3,
            "challenges_per_chip": 2,
            "nominal_corner": {"process": "tt", "vdd": 1.8, "temp": 27.0},
            "temps": [-40.0, 27.0, 125.0],
            "vdds": [1.62, 1.8, 1.98],
            "process_corners": {
                "tt": {"nmos_dvth0": 0.0, "pmos_dvth0": 0.0, "nmos_u0_scale": 1.0, "pmos_u0_scale": 1.0},
                "ff": {"nmos_dvth0": -0.045, "pmos_dvth0": 0.045, "nmos_u0_scale": 1.1, "pmos_u0_scale": 1.1},
                "ss": {"nmos_dvth0": 0.045, "pmos_dvth0": -0.045, "nmos_u0_scale": 0.9, "pmos_u0_scale": 0.9},
                "sf": {"nmos_dvth0": 0.045, "pmos_dvth0": 0.045, "nmos_u0_scale": 0.9, "pmos_u0_scale": 1.1},
                "fs": {"nmos_dvth0": -0.045, "pmos_dvth0": -0.045, "nmos_u0_scale": 1.1, "pmos_u0_scale": 0.9},
            },
        },
    }

    report = run_pvt_grid(cfg, san, tmp_path, tmp_path)
    assert report["total_corners"] == 45
    assert report["num_chips"] == 3
    assert report["total_simulations"] == 45 * 3 * 2
    assert (tmp_path / "pvt_report.json").exists()
    csv_lines = (tmp_path / "pvt_corners.csv").read_text().strip().splitlines()
    assert len(csv_lines) == 46
    npz = np.load(tmp_path / "pvt_matrix.npz")
    assert npz["corners"].shape == (45, 3, 2)
    assert npz["nominal"].shape == (3, 2)
