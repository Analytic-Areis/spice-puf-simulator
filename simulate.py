#!/usr/bin/env python3
"""Netlist-agnostic PySpice + pypuf simulator with 45-corner PVT grid analysis."""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import ctypes.util
import json
import multiprocessing
import os
import re
import shutil
import time
from itertools import combinations, product
from pathlib import Path
from typing import Any

import numpy as np
import pypuf.io
import pypuf.metrics
from pypuf.simulation import Simulation
from PySpice.Spice.Netlist import Circuit
from PySpice.Spice.NgSpice.RawFile import RawFile
from PySpice.Spice.NgSpice.Shared import NgSpiceShared
from PySpice.Spice.Simulation import CircuitSimulator
from PySpice.Unit import u_ns, u_ps

BASE_DIR = Path(__file__).resolve().parent
_BACKEND_READY = False

DEFAULT_PROCESS_CORNERS: dict[str, dict[str, Any]] = {
    "tt": {"nmos_dvth0": 0.0, "pmos_dvth0": 0.0, "nmos_u0_scale": 1.00, "pmos_u0_scale": 1.00},
    "ff": {"nmos_dvth0": -0.045, "pmos_dvth0": 0.045, "nmos_u0_scale": 1.10, "pmos_u0_scale": 1.10},
    "ss": {"nmos_dvth0": 0.045, "pmos_dvth0": -0.045, "nmos_u0_scale": 0.90, "pmos_u0_scale": 0.90},
    "sf": {"nmos_dvth0": 0.045, "pmos_dvth0": 0.045, "nmos_u0_scale": 0.90, "pmos_u0_scale": 1.10},
    "fs": {"nmos_dvth0": -0.045, "pmos_dvth0": -0.045, "nmos_u0_scale": 1.10, "pmos_u0_scale": 0.90},
}


def setup_ngspice(backend: str = "auto") -> str:
    """Configure NGSPICE ('shared' via libngspice or 'subprocess') + PySpice fixes."""
    global _BACKEND_READY
    if not _BACKEND_READY:
        if not os.environ.get("SPICE_LIB_DIR"):
            for candidate in ("/opt/homebrew/share/ngspice", "/usr/local/share/ngspice", "/usr/share/ngspice"):
                if (Path(candidate) / "scripts" / "spinit").is_file():
                    os.environ["SPICE_LIB_DIR"] = candidate
                    break

        orig_hdr = RawFile._read_header
        skip_prefixes = (b"Note:", b"Using ", b"Command:")

        def _hdr(self: RawFile, stdout: bytes) -> bytes:
            marker = b"Binary:" + os.linesep.encode("ascii")
            idx = stdout.find(marker)
            if idx > 0:
                lines = [l for l in stdout[:idx].splitlines(keepends=True) if not l.lstrip().startswith(skip_prefixes)]
                stdout = b"".join(lines) + stdout[idx:]
            return orig_hdr(self, stdout)

        def _data(self: RawFile, raw: bytes) -> None:
            cols = self.number_of_variables if self.flags == "real" else 2 * self.number_of_variables
            arr = np.frombuffer(raw, count=cols * self.number_of_points, dtype="f8").copy()
            arr = arr.reshape((self.number_of_points, cols)).transpose()
            if self.flags == "complex":
                c_arr = np.array(arr[0::2], dtype="complex128")
                c_arr.imag = arr[1::2]
                arr = c_arr
            for var in self.variables.values():
                var.data = arr[var.index]

        RawFile._read_header = _hdr
        RawFile._read_variable_data = _data

        from PySpice.Spice.NgSpice.Shared import ffi, ffi_string_utf8

        benign = ("Warning:", "Note:", "Checking parameters for BSIM")
        orig_send = NgSpiceShared._send_char
        orig_exec = NgSpiceShared.exec_command

        @staticmethod
        def _send(msg_c: object, ng_id: int, user_data: object) -> int:
            handle = ffi.from_handle(user_data)
            msg = ffi_string_utf8(msg_c)
            prefix, _, content = msg.partition(" ")
            if prefix == "stderr" and (not content.strip() or content.lstrip().startswith(benign)):
                handle._stderr.append(content)
                return handle.send_char(msg, ng_id)
            return orig_send(msg_c, ng_id, user_data)

        def _exec(self: NgSpiceShared, cmd: str, join_lines: bool = True) -> object:
            try:
                return orig_exec(self, cmd, join_lines=join_lines)
            except Exception:
                if not self._error_in_stdout and self._error_in_stderr and all(
                    not l.strip() or l.lstrip().startswith(benign) for l in self._stderr
                ):
                    self._error_in_stderr = False
                    return self.stdout if join_lines else self._stdout
                raise

        NgSpiceShared._send_char = _send
        NgSpiceShared.exec_command = _exec
        _BACKEND_READY = True

    if backend == "subprocess":
        CircuitSimulator.DEFAULT_SIMULATOR = "ngspice-subprocess"
        return "ngspice-subprocess"

    candidates = [
        os.environ.get("NGSPICE_LIBRARY_PATH", ""),
        "/opt/homebrew/lib/libngspice.dylib",
        "/usr/local/lib/libngspice.dylib",
        "/usr/lib/libngspice.so",
        "/usr/lib/x86_64-linux-gnu/libngspice.so",
        "/usr/lib/aarch64-linux-gnu/libngspice.so",
        ctypes.util.find_library("ngspice") or "",
    ]
    for path in candidates:
        if path and Path(path).exists():
            stem, ext = os.path.splitext(path)
            NgSpiceShared.LIBRARY_PATH = path if "{}" in path else f"{stem}{{}}{ext}"
            CircuitSimulator.DEFAULT_SIMULATOR = "ngspice-shared"
            return "ngspice-shared"

    if backend == "auto" and shutil.which("ngspice"):
        CircuitSimulator.DEFAULT_SIMULATOR = "ngspice-subprocess"
        return "ngspice-subprocess"

    raise RuntimeError("NGSPICE not found. Install libngspice or ngspice CLI.")


def sanitize_netlist(raw_text: str, netlist_dir: Path) -> str:
    """Strip standalone simulation commands (.tran/.control/.end) and resolve .include paths."""
    cleaned_lines: list[str] = []
    in_control = False
    skip_continuation = False
    strip_cmds = (".tran", ".op", ".dc", ".ac", ".temp", ".end", ".title")

    for line in raw_text.splitlines():
        stripped = line.strip()
        lower = stripped.lower()

        if in_control:
            if lower.startswith(".endc"):
                in_control = False
            continue

        if lower.startswith(".control"):
            in_control = True
            continue

        if skip_continuation:
            if stripped.startswith("+"):
                continue
            skip_continuation = False

        if any(lower == cmd or lower.startswith(cmd + " ") for cmd in strip_cmds):
            skip_continuation = not lower.startswith(".end")
            continue

        inc_match = re.match(r'^(\s*\.(?:include|lib)\s+)(["\']?)([^"\'\s]+)\2(.*)$', line, flags=re.IGNORECASE)
        if inc_match:
            prefix, _, rel_path, suffix = inc_match.groups()
            candidate = Path(rel_path)
            if not candidate.is_absolute():
                resolved = (netlist_dir / candidate).resolve()
                if not resolved.exists():
                    alt = (BASE_DIR / candidate).resolve()
                    if alt.exists():
                        resolved = alt
                line = f'{prefix}"{resolved}"{suffix}'

        cleaned_lines.append(line)

    return "\n".join(cleaned_lines)


def _shift_model_card_text(
    model_text: str,
    nmos_dvth0: float = 0.0,
    pmos_dvth0: float = 0.0,
    nmos_u0_scale: float = 1.0,
    pmos_u0_scale: float = 1.0,
) -> str:
    """Apply global corner shifts (VTH0, U0) to NMOS/PMOS .MODEL cards in a SPICE library."""
    blocks = re.split(r"(?=^\s*\.model\b)", model_text, flags=re.IGNORECASE | re.MULTILINE)
    out: list[str] = []
    for blk in blocks:
        hdr = re.match(r"^\s*\.model\s+[A-Za-z0-9_]+\s+(nmos|pmos)\b", blk, flags=re.IGNORECASE)
        if hdr:
            mtype = hdr.group(1).lower()
            dvth = nmos_dvth0 if mtype == "nmos" else pmos_dvth0
            u0_scale = nmos_u0_scale if mtype == "nmos" else pmos_u0_scale
            if dvth != 0.0:
                blk = re.sub(
                    r"(?<=[\s+(])(VTH0\s*=\s*)([+-]?[0-9.eE+-]+)",
                    lambda m: f"{m.group(1)}{float(m.group(2)) + dvth:.7g}",
                    blk,
                    flags=re.IGNORECASE,
                )
            if u0_scale != 1.0:
                blk = re.sub(
                    r"(?<=[\s+(])(U0\s*=\s*)([+-]?[0-9.eE+-]+)",
                    lambda m: f"{m.group(1)}{float(m.group(2)) * u0_scale:.7g}",
                    blk,
                    flags=re.IGNORECASE,
                )
        out.append(blk)
    return "".join(out)


def prepare_corner_netlists(
    sanitized_text: str,
    process_corners: dict[str, dict[str, Any]],
    cfg_dir: Path,
    cache_dir: Path,
) -> dict[str, str]:
    """Build per-process-corner netlist templates (tt/ff/ss/sf/fs) without altering source .lib files."""
    corner_dir = cache_dir / ".corner_models"
    corner_dir.mkdir(parents=True, exist_ok=True)
    inc_pattern = re.compile(r'^(\s*\.(?:include|lib)\s+)(["\']?)([^"\'\s]+)\2(.*)$', flags=re.IGNORECASE | re.MULTILINE)

    corner_templates: dict[str, str] = {}
    for corner_name, spec in process_corners.items():
        explicit_model = spec.get("model_file")
        n_dvth = float(spec.get("nmos_dvth0", 0.0))
        p_dvth = float(spec.get("pmos_dvth0", 0.0))
        n_u0 = float(spec.get("nmos_u0_scale", 1.0))
        p_u0 = float(spec.get("pmos_u0_scale", 1.0))

        if explicit_model:
            mpath = Path(explicit_model)
            if not mpath.is_absolute():
                mpath = (cfg_dir / mpath).resolve()
            if not mpath.is_file():
                raise FileNotFoundError(f"Corner '{corner_name}' model_file not found: {mpath}")
            corner_templates[corner_name] = inc_pattern.sub(
                lambda m: f'{m.group(1)}"{mpath}"{m.group(4)}', sanitized_text
            )
            continue

        if n_dvth == 0.0 and p_dvth == 0.0 and n_u0 == 1.0 and p_u0 == 1.0:
            corner_templates[corner_name] = sanitized_text
            continue

        def _rewrite_inc(match: re.Match[str]) -> str:
            prefix, _, orig_path_str, suffix = match.groups()
            orig_path = Path(orig_path_str)
            if not orig_path.is_file():
                return match.group(0)
            shifted_text = _shift_model_card_text(
                orig_path.read_text(),
                nmos_dvth0=n_dvth,
                pmos_dvth0=p_dvth,
                nmos_u0_scale=n_u0,
                pmos_u0_scale=p_u0,
            )
            out_lib = corner_dir / f"{corner_name}_{orig_path.name}"
            out_lib.write_text(shifted_text)
            return f'{prefix}"{out_lib.resolve()}"{suffix}'

        corner_templates[corner_name] = inc_pattern.sub(_rewrite_inc, sanitized_text)

    return corner_templates


def sample_mismatch(cfg: dict[str, Any], seed: int) -> dict[str, float]:
    """Sample all chip-level Gaussian mismatch parameters defined in config.json."""
    rng = np.random.default_rng(seed)
    sampled: dict[str, float] = {}

    for spec in cfg.get("mismatch", {}).get("params", []):
        prefix = str(spec["prefix"])
        count = int(spec.get("count", 1))
        indexed = bool(spec.get("indexed", count > 1))
        mean = float(spec.get("mean", 0.0))

        if "rel_std" in spec:
            std = abs(mean) * float(spec["rel_std"])
        else:
            std = float(spec.get("std", 0.0))

        vals = rng.normal(mean, std, size=count) if std > 0 else np.full(count, mean, dtype=float)
        if "min" in spec:
            vals = np.maximum(vals, float(spec["min"]))
        if "max" in spec:
            vals = np.minimum(vals, float(spec["max"]))

        for i in range(count):
            key = f"{prefix}{i}" if indexed else prefix
            sampled[key] = float(vals[i])

    return sampled


def render_netlist(
    sanitized_template: str,
    cfg: dict[str, Any],
    challenge_01: np.ndarray,
    mismatch: dict[str, float],
    vdd: float,
    temp: float | None = None,
) -> str:
    """Inject VDD, challenge bits, and mismatch parameters into any custom .cir."""
    n = int(cfg["n_bits"])
    chal_cfg = cfg.get("challenge", {})
    chal_mode = str(chal_cfg.get("mode", "dc_nodes"))
    prefix = str(chal_cfg.get("node_prefix", "c"))
    comp_prefix = str(chal_cfg.get("complement_prefix", "cb"))
    include_comp = bool(chal_cfg.get("include_complement", False))
    auto_inject = bool(chal_cfg.get("auto_inject", True))
    active_temp = float(cfg["temp"] if temp is None else temp)

    text = sanitized_template

    chal_sources: list[str] = []
    for i in range(n):
        bit = int(challenge_01[i])
        volts = vdd if bit == 1 else 0.0
        comp_volts = 0.0 if bit == 1 else vdd
        chal_sources.append(f"Vc{i} {prefix}{i} 0 DC {volts:.6g}")
        if include_comp:
            chal_sources.append(f"Vcb{i} {comp_prefix}{i} 0 DC {comp_volts:.6g}")
        text = text.replace(f"{{{{{prefix}{i}}}}}", str(bit))
        text = text.replace(f"{{{{{prefix}{i}_v}}}}", f"{volts:.6g}")
        text = text.replace(f"{{{{C{i}}}}}", str(bit))
        text = text.replace(f"{{{{C{i}_V}}}}", f"{volts:.6g}")

    had_chal_placeholder = (
        "{{CHALLENGE_SOURCES}}" in sanitized_template
        or any(f"{{{{{prefix}{i}}}}}" in sanitized_template or f"{{{{C{i}}}}}" in sanitized_template for i in range(n))
    )
    text = text.replace("{{CHALLENGE_SOURCES}}", "\n".join(chal_sources))
    text = text.replace("{{VDD}}", f"{vdd:.6g}")
    text = text.replace("{{N_BITS}}", str(n))
    text = text.replace("{{TEMP}}", f"{active_temp:.6g}")

    params: dict[str, float] = {"VDD": vdd}
    for k, val in mismatch.items():
        placeholder = f"{{{{{k}}}}}"
        if placeholder in text:
            text = text.replace(placeholder, f"{val:.6g}")
        params[k] = val

    if chal_mode == "params":
        as_voltage = bool(chal_cfg.get("as_voltage", False))
        for i in range(n):
            bit = int(challenge_01[i])
            params[f"{prefix}{i}"] = (vdd if bit == 1 else 0.0) if as_voltage else float(bit)
            if include_comp:
                params[f"{comp_prefix}{i}"] = (0.0 if bit == 1 else vdd) if as_voltage else float(1 - bit)

    override_keys = {k.lower() for k in params}
    filtered_lines: list[str] = []
    for line in text.splitlines():
        if line.strip().lower().startswith(".param"):
            assignments = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\s]+)", line)
            kept = [f"{k}={v}" for k, v in assignments if k.lower() not in override_keys]
            if kept:
                filtered_lines.append(".param " + " ".join(kept))
            continue
        filtered_lines.append(line)

    param_header = ".param " + " ".join(f"{k}={v:.6g}" for k, v in params.items())
    parts = [param_header, "\n".join(filtered_lines)]

    if chal_mode == "dc_nodes" and auto_inject and not had_chal_placeholder:
        parts.append("\n".join(chal_sources))

    return "\n".join(parts)


def _rising_edge_frequency(time_s: np.ndarray, wave: np.ndarray, threshold: float, settle_s: float) -> float:
    """Compute average oscillation frequency via sub-timestep linear interpolation."""
    mask = time_s >= settle_s
    t = time_s[mask]
    v = wave[mask] - threshold
    if len(t) < 4:
        raise RuntimeError(
            f"Too few samples after settle_ns={settle_s*1e9:g}. Increase tran_end_ns or lower settle_ns."
        )

    crossings = np.where((v[:-1] <= 0.0) & (v[1:] > 0.0))[0]
    if len(crossings) < 2:
        raise RuntimeError(
            f"Found only {len(crossings)} rising threshold crossings after settle_ns={settle_s*1e9:g}; "
            "circuit may not be oscillating or tran_end_ns is too short for slow SS/low-VDD corners."
        )

    t_cross = []
    for idx in crossings:
        dv = v[idx + 1] - v[idx]
        frac = 0.0 if dv == 0.0 else -v[idx] / dv
        t_cross.append(t[idx] + frac * (t[idx + 1] - t[idx]))

    return float((len(t_cross) - 1) / (t_cross[-1] - t_cross[0]))


def measure_readout(analysis: Any, readout_cfg: dict[str, Any], vdd: float) -> tuple[int, dict[str, float]]:
    """Extract +1 / -1 response bit and diagnostics according to readout.mode."""
    mode = str(readout_cfg.get("mode", "voltage")).lower()
    invert = bool(readout_cfg.get("invert", False))
    time_s = np.asarray(analysis.time, dtype=float)

    def _node(name: str) -> np.ndarray:
        key = name.lower()
        if key not in analysis.nodes:
            avail = ", ".join(sorted(analysis.nodes.keys()))
            raise KeyError(f"Readout node '{name}' not found in NGSPICE output. Available nodes: {avail}")
        return np.asarray(analysis[key], dtype=float)

    sample_ns = readout_cfg.get("sample_time_ns")
    sample_idx = -1 if sample_ns is None else int(np.argmin(np.abs(time_s - float(sample_ns) * 1e-9)))

    if mode == "voltage":
        node = str(readout_cfg["node"])
        thresh = vdd / 2.0 if readout_cfg.get("threshold") is None else float(readout_cfg["threshold"])
        val = float(_node(node)[sample_idx])
        bit = 1 if val > thresh else -1
        diag = {f"v({node})": val, "threshold": thresh}
    elif mode == "diff_voltage":
        n_pos = str(readout_cfg["node_pos"])
        n_neg = str(readout_cfg["node_neg"])
        v_pos = float(_node(n_pos)[sample_idx])
        v_neg = float(_node(n_neg)[sample_idx])
        bit = 1 if v_pos > v_neg else -1
        diag = {f"v({n_pos})": v_pos, f"v({n_neg})": v_neg}
    elif mode == "freq_compare":
        n_a = str(readout_cfg["node_a"])
        n_b = str(readout_cfg["node_b"])
        thresh = vdd / 2.0 if readout_cfg.get("threshold") is None else float(readout_cfg["threshold"])
        settle_s = float(readout_cfg.get("settle_ns", 0.2)) * 1e-9
        fa = _rising_edge_frequency(time_s, _node(n_a), thresh, settle_s)
        fb = _rising_edge_frequency(time_s, _node(n_b), thresh, settle_s)
        bit = 1 if fa > fb else -1
        diag = {f"freq({n_a})_hz": fa, f"freq({n_b})_hz": fb}
    else:
        raise ValueError(f"Unsupported readout.mode '{mode}'. Choose 'voltage', 'diff_voltage', or 'freq_compare'.")

    if invert:
        bit = -bit
    return bit, diag


def _eval_worker(args: tuple[str, float, float, float, float, dict[str, Any], str]) -> int:
    netlist_body, vdd, temp, step_ps, end_ns, readout_cfg, backend = args
    setup_ngspice(backend)
    circuit = Circuit("CustomSpicePUF")
    circuit.raw_spice = netlist_body
    sim = circuit.simulator(temperature=temp, nominal_temperature=27.0)
    analysis = sim.transient(step_time=step_ps @ u_ps, end_time=end_ns @ u_ns)
    bit, _ = measure_readout(analysis, readout_cfg, vdd)
    return bit


class CustomSpicePUF(Simulation):
    """Generic pypuf Simulation wrapper for arbitrary user-supplied SPICE .cir netlists."""

    def __init__(
        self,
        cfg: dict[str, Any],
        sanitized_template: str,
        seed: int,
        vdd: float | None = None,
        temp: float | None = None,
    ) -> None:
        self.cfg = cfg
        self.sanitized_template = sanitized_template
        self._n = int(cfg["n_bits"])
        self.seed_val = int(seed)
        self.vdd = float(cfg["vdd"] if vdd is None else vdd)
        self.temp = float(cfg["temp"] if temp is None else temp)
        self.mismatch = sample_mismatch(cfg, self.seed_val)

    @property
    def challenge_length(self) -> int:
        return self._n

    @property
    def response_length(self) -> int:
        return 1

    def render(self, challenge_01: np.ndarray) -> str:
        return render_netlist(self.sanitized_template, self.cfg, challenge_01, self.mismatch, self.vdd, self.temp)

    def eval_with_diagnostics(self, challenge_01: np.ndarray) -> tuple[int, dict[str, float]]:
        setup_ngspice(str(self.cfg.get("backend", "auto")))
        circuit = Circuit("CustomSpicePUF")
        circuit.raw_spice = self.render(challenge_01)
        sim = circuit.simulator(temperature=self.temp, nominal_temperature=27.0)
        analysis = sim.transient(
            step_time=float(self.cfg["tran_step_ps"]) @ u_ps,
            end_time=float(self.cfg["tran_end_ns"]) @ u_ns,
        )
        return measure_readout(analysis, self.cfg["readout"], self.vdd)

    def _eval_single(self, challenge_01: np.ndarray) -> int:
        bit, _ = self.eval_with_diagnostics(challenge_01)
        return bit

    def eval(self, challenges: np.ndarray) -> np.ndarray:
        challenges = np.asarray(challenges)
        if challenges.ndim != 2 or challenges.shape[1] != self._n:
            raise ValueError(f"Expected challenges shape (N, {self._n}), got {challenges.shape}.")
        challenges_01 = ((1 - challenges) // 2).astype(np.int8)
        readout_cfg = self.cfg["readout"]
        backend = str(self.cfg.get("backend", "auto"))
        step_ps = float(self.cfg["tran_step_ps"])
        end_ns = float(self.cfg["tran_end_ns"])

        tasks = [
            (self.render(challenges_01[i]), self.vdd, self.temp, step_ps, end_ns, readout_cfg, backend)
            for i in range(len(challenges_01))
        ]
        workers = self.cfg.get("workers") or (os.cpu_count() or 1)
        workers = min(max(1, int(workers)), max(1, len(tasks)))
        if workers == 1 or len(tasks) <= 2:
            res = [_eval_worker(t) for t in tasks]
        else:
            ctx = multiprocessing.get_context("spawn")
            with concurrent.futures.ProcessPoolExecutor(
                max_workers=workers, mp_context=ctx, initializer=setup_ngspice, initargs=(backend,)
            ) as ex:
                res = list(ex.map(_eval_worker, tasks, chunksize=max(1, len(tasks) // (workers * 4))))
        return np.asarray(res, dtype=np.int8).reshape(len(tasks), 1)


def _eval_batch_with_executor(
    executor: concurrent.futures.ProcessPoolExecutor | None,
    tasks: list[tuple[str, float, float, float, float, dict[str, Any], str]],
) -> np.ndarray:
    if executor is None or len(tasks) <= 2:
        res = [_eval_worker(t) for t in tasks]
    else:
        workers = getattr(executor, "_max_workers", 4)
        chunksize = max(1, len(tasks) // (workers * 4))
        res = list(executor.map(_eval_worker, tasks, chunksize=chunksize))
    return np.asarray(res, dtype=np.int8)


def run_pvt_grid(
    cfg: dict[str, Any],
    sanitized_template: str,
    cfg_dir: Path,
    results_dir: Path,
    num_chips_override: int | None = None,
    challenges_override: int | None = None,
) -> dict[str, Any]:
    """Run full Process x Voltage x Temperature grid across N Monte-Carlo chips."""
    ev_cfg = cfg["evaluation"]
    grid_cfg = ev_cfg["pvt_grid"]
    num_chips = int(num_chips_override if num_chips_override is not None else grid_cfg.get("num_chips", 50))
    n_chal = int(challenges_override if challenges_override is not None else grid_cfg.get("challenges_per_chip", 4))
    base_seed = int(grid_cfg.get("chip_seed", ev_cfg.get("chip_seed", 1)))
    chal_seed = int(grid_cfg.get("challenge_seed", 202))

    temps = [float(t) for t in grid_cfg.get("temps", [-40.0, 27.0, 125.0])]
    vdds = [float(v) for v in grid_cfg.get("vdds", [round(float(cfg["vdd"]) * 0.9, 4), float(cfg["vdd"]), round(float(cfg["vdd"]) * 1.1, 4)])]
    process_corners = grid_cfg.get("process_corners", DEFAULT_PROCESS_CORNERS)

    nom_cfg = grid_cfg.get("nominal_corner", {})
    nom_proc = str(nom_cfg.get("process", "tt" if "tt" in process_corners else next(iter(process_corners))))
    nom_vdd = float(nom_cfg.get("vdd", cfg["vdd"]))
    nom_temp = float(nom_cfg.get("temp", cfg["temp"]))

    corner_templates = prepare_corner_netlists(sanitized_template, process_corners, cfg_dir, results_dir)
    challenges = pypuf.io.random_inputs(n=int(cfg["n_bits"]), N=n_chal, seed=chal_seed)
    challenges_01 = ((1 - challenges) // 2).astype(np.int8)

    mismatches = [sample_mismatch(cfg, base_seed + i) for i in range(num_chips)]
    corners = list(product(process_corners.keys(), vdds, temps))
    total_corners = len(corners)

    backend = str(cfg.get("backend", "auto"))
    readout_cfg = cfg["readout"]
    step_ps = float(cfg["tran_step_ps"])
    end_ns = float(grid_cfg.get("tran_end_ns", cfg["tran_end_ns"]))
    workers = cfg.get("workers") or (os.cpu_count() or 1)
    workers = min(max(1, int(workers)), max(1, num_chips * n_chal))

    print(
        f"\n=== Running PVT Grid: {len(process_corners)} process x {len(vdds)} Vdd x {len(temps)} Temp "
        f"= {total_corners} corners x {num_chips} chips x {n_chal} challenges ({total_corners * num_chips * n_chal} sims) ==="
    )

    t0 = time.perf_counter()
    mp_ctx = multiprocessing.get_context("spawn")
    executor = (
        concurrent.futures.ProcessPoolExecutor(
            max_workers=workers, mp_context=mp_ctx, initializer=setup_ngspice, initargs=(backend,)
        )
        if workers > 1
        else None
    )

    try:
        def _eval_corner(proc_name: str, vdd_val: float, temp_val: float) -> np.ndarray:
            tmpl = corner_templates[proc_name]
            tasks = [
                (
                    render_netlist(tmpl, cfg, challenges_01[j], mismatches[i], vdd_val, temp_val),
                    vdd_val,
                    temp_val,
                    step_ps,
                    end_ns,
                    readout_cfg,
                    backend,
                )
                for i in range(num_chips)
                for j in range(n_chal)
            ]
            return _eval_batch_with_executor(executor, tasks).reshape(num_chips, n_chal)

        # Evaluate nominal baseline first (or reuse if exact corner exists in grid)
        nom_key = (nom_proc, nom_vdd, nom_temp)
        corner_results = np.empty((total_corners, num_chips, n_chal), dtype=np.int8)
        nom_responses: np.ndarray | None = None

        for idx, (proc_name, vdd_val, temp_val) in enumerate(corners):
            mat = _eval_corner(proc_name, vdd_val, temp_val)
            corner_results[idx] = mat
            if (proc_name, vdd_val, temp_val) == nom_key:
                nom_responses = mat
            if (idx + 1) % max(1, total_corners // 9) == 0 or (idx + 1) == total_corners:
                print(f"  Progress: {idx + 1}/{total_corners} corners complete ({proc_name} @ {vdd_val:g}V, {temp_val:g}C)")

        if nom_responses is None:
            nom_responses = _eval_corner(nom_proc, nom_vdd, nom_temp)
    finally:
        if executor is not None:
            executor.shutdown(wait=True)

    elapsed = time.perf_counter() - t0

    # Intra-chip stability across all corners vs nominal
    matches = corner_results == nom_responses[None, :, :]  # (C, num_chips, n_chal)
    per_corner_rel = matches.mean(axis=(1, 2))
    per_corner_flips = (~matches).sum(axis=(1, 2))
    per_chip_all_corners_ok = matches.all(axis=(0, 2))  # (num_chips,)
    per_chip_rel = matches.mean(axis=(0, 2))

    zero_err_chips = int(per_chip_all_corners_ok.sum())
    zero_err_rate = float(zero_err_chips / num_chips)
    overall_rel = float(matches.mean())
    overall_ber = 1.0 - overall_rel

    # Inter-chip uniqueness at nominal corner across all num_chips
    if n_chal == 1:
        p_one = float((nom_responses == 1).mean())
        inter_hd_nom = 2.0 * p_one * (1.0 - p_one) if num_chips < 2 else float(
            np.mean([np.mean(r1 != r2) for r1, r2 in combinations(nom_responses, 2)])
        )
    else:
        inter_hd_nom = float(np.mean([np.mean(r1 != r2) for r1, r2 in combinations(nom_responses, 2)])) if num_chips >= 2 else 0.0

    corner_rows = []
    for idx, (proc_name, vdd_val, temp_val) in enumerate(corners):
        rel = float(per_corner_rel[idx])
        flips = int(per_corner_flips[idx])
        corner_rows.append(
            {
                "corner": f"{proc_name}_{vdd_val:g}V_{temp_val:g}C",
                "process": proc_name,
                "vdd": vdd_val,
                "temp": temp_val,
                "reliability": round(rel, 6),
                "ber": round(1.0 - rel, 6),
                "flips": flips,
                "total": num_chips * n_chal,
            }
        )

    corner_rows_sorted = sorted(corner_rows, key=lambda r: r["reliability"])

    csv_path = results_dir / "pvt_corners.csv"
    with csv_path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(corner_rows[0].keys()))
        writer.writeheader()
        writer.writerows(corner_rows_sorted)

    np.savez_compressed(
        results_dir / "pvt_matrix.npz",
        challenges=challenges,
        nominal=nom_responses,
        corners=corner_results,
        corner_names=np.array([r["corner"] for r in corner_rows]),
    )

    pvt_report = {
        "total_corners": total_corners,
        "process_corners": list(process_corners.keys()),
        "vdds": vdds,
        "temps": temps,
        "nominal_corner": {"process": nom_proc, "vdd": nom_vdd, "temp": nom_temp},
        "num_chips": num_chips,
        "challenges_per_chip": n_chal,
        "total_simulations": total_corners * num_chips * n_chal,
        "elapsed_seconds": round(elapsed, 3),
        "zero_error_chips": zero_err_chips,
        "zero_error_chip_rate": round(zero_err_rate, 6),
        "overall_reliability": round(overall_rel, 6),
        "overall_ber": round(overall_ber, 6),
        "worst_chip_reliability": round(float(per_chip_rel.min()), 6),
        "nominal_inter_chip_hd": round(inter_hd_nom, 6),
        "worst_corner": corner_rows_sorted[0],
        "best_corner": corner_rows_sorted[-1],
        "corners": corner_rows_sorted,
    }
    (results_dir / "pvt_report.json").write_text(json.dumps(pvt_report, indent=2) + "\n")

    print("\n=== 45-Corner PVT Grid Summary ===")
    print(f"Elapsed:                  {elapsed:.2f} s")
    print(f"Chips Tested:             {num_chips} x {n_chal} challenges across {total_corners} corners")
    print(f"Zero-Error Chips (All {total_corners}): {zero_err_chips}/{num_chips} ({zero_err_rate:.2%})")
    print(f"Overall PVT Reliability:  {overall_rel:.2%} (BER = {overall_ber:.2%})")
    print(f"Worst Chip Reliability:   {float(per_chip_rel.min()):.2%}")
    print(f"Worst Corner:             {corner_rows_sorted[0]['corner']} ({corner_rows_sorted[0]['reliability']:.2%}, {corner_rows_sorted[0]['flips']} flips)")
    print(f"Nominal Inter-Chip HD:    {inter_hd_nom:.2%}")
    print(f"Saved PVT reports ->      {results_dir / 'pvt_report.json'} & {csv_path}")
    return pvt_report


def run_lr_attack(train_crps: pypuf.io.ChallengeResponseSet, test_crps: pypuf.io.ChallengeResponseSet, epochs: int) -> float:
    """Train pypuf LRAttack2021 (patched for NumPy 2.x scalar assignment)."""
    import pypuf.attack
    from pypuf.simulation import XORArbiterPUF
    from pypuf.simulation.base import LTFArray

    def _keras_to_pypuf(self: Any, keras_model: Any) -> LTFArray:
        n, k = self.crps.challenges.shape[1], self.k
        w = np.zeros((k, n))
        b = np.zeros((k,))
        for idx in range(k):
            lw = keras_model.layers[idx + 1].get_weights()
            w[idx] = lw[0][:, 0]
            b[idx] = float(np.asarray(lw[1]).reshape(-1)[0])
        return LTFArray(weight_array=w, bias=b, transform=XORArbiterPUF.transform_atf)

    pypuf.attack.LRAttack2021.keras_to_pypuf = _keras_to_pypuf
    model = pypuf.attack.LRAttack2021(
        train_crps, seed=42, k=1, bs=64, lr=0.01, epochs=epochs, stop_validation_accuracy=1.0
    ).fit()
    return float(np.mean(pypuf.metrics.accuracy(model, test_crps)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=BASE_DIR / "config.json", help="Path to JSON config")
    parser.add_argument("--cir", type=Path, default=None, help="Override path to custom .cir netlist")
    parser.add_argument("--out-dir", type=Path, default=BASE_DIR / "results", help="Directory for outputs")
    parser.add_argument("--dump-netlist", action="store_true", help="Print rendered SPICE netlist for 1 challenge and exit")
    parser.add_argument("--validate", action="store_true", help="Run 1 challenge simulation and print readout diagnostics")
    parser.add_argument("--overwrite", action="store_true", help="Re-simulate even if results/crps.npz exists")
    parser.add_argument("--pvt-only", action="store_true", help="Run only the multi-corner PVT grid sweep")
    parser.add_argument("--pvt-chips", type=int, default=None, help="Override pvt_grid.num_chips (e.g. 1000)")
    parser.add_argument("--pvt-challenges", type=int, default=None, help="Override pvt_grid.challenges_per_chip")
    args = parser.parse_args()

    cfg = json.loads(args.config.read_text())
    cfg_dir = args.config.resolve().parent
    cir_path = args.cir if args.cir is not None else Path(cfg["netlist_file"])
    if not cir_path.is_absolute():
        cir_path = (cfg_dir / cir_path).resolve()
    if not cir_path.is_file():
        raise FileNotFoundError(f"Custom .cir file not found: {cir_path}")

    sanitized = sanitize_netlist(cir_path.read_text(), cir_path.parent)
    backend = setup_ngspice(str(cfg.get("backend", "auto")))
    ev_cfg = cfg["evaluation"]
    puf = CustomSpicePUF(cfg, sanitized, seed=int(ev_cfg["chip_seed"]))

    if args.dump_netlist:
        c01 = np.zeros(puf.challenge_length, dtype=np.int8)
        c01[1::2] = 1
        print(puf.render(c01))
        return

    if args.validate:
        c01 = np.zeros(puf.challenge_length, dtype=np.int8)
        c01[1::2] = 1
        t0 = time.perf_counter()
        bit, diag = puf.eval_with_diagnostics(c01)
        dt = time.perf_counter() - t0
        print(f"Validation passed in {dt*1000:.1f} ms (backend={backend})")
        print(f"  Netlist:     {cir_path}")
        print(f"  Readout:     {cfg['readout']['mode']} -> response={bit:+d}")
        print(f"  Diagnostics: {diag}")
        return

    results_dir = args.out_dir
    results_dir.mkdir(parents=True, exist_ok=True)

    if args.pvt_only:
        if "pvt_grid" not in ev_cfg:
            raise ValueError("No 'evaluation.pvt_grid' section found in config.json.")
        run_pvt_grid(
            cfg,
            sanitized,
            cfg_dir,
            results_dir,
            num_chips_override=args.pvt_chips,
            challenges_override=args.pvt_challenges,
        )
        return

    crp_path = results_dir / "crps.npz"
    if crp_path.exists() and not args.overwrite:
        crps = pypuf.io.ChallengeResponseSet.load(str(crp_path))
        sim_time = 0.0
        print(f"Loaded cached CRPs: {crp_path} ({len(crps)} CRPs)")
    else:
        t0 = time.perf_counter()
        crps = pypuf.io.ChallengeResponseSet.from_simulation(
            puf, N=int(ev_cfg["num_crps"]), seed=int(ev_cfg["challenge_seed"])
        )
        sim_time = time.perf_counter() - t0
        crps.save(str(crp_path))
        print(f"Simulated & saved {len(crps)} CRPs in {sim_time:.2f} s -> {crp_path}")

    bias = float(np.mean(pypuf.metrics.bias_data(crps.responses)))
    ones_frac = float(np.mean(crps.responses == 1))

    uniq_ch = pypuf.io.random_inputs(n=puf.challenge_length, N=int(ev_cfg["uniqueness_crps"]), seed=101)
    chips = [
        CustomSpicePUF(cfg, sanitized, seed=int(ev_cfg["chip_seed"]) + i)
        for i in range(int(ev_cfg["num_uniqueness_chips"]))
    ]
    chip_resp = np.stack([c.eval(uniq_ch).reshape(len(uniq_ch), 1) for c in chips], axis=0)
    uniqueness = float(np.mean(pypuf.metrics.uniqueness_data(chip_resp)))
    inter_hd = float(np.mean([np.mean(r1 != r2) for r1, r2 in combinations(chip_resp, 2)]))

    pvt_sub = crps[: min(int(ev_cfg["pvt_crps"]), len(crps))]
    pvt_results: dict[str, float] = {}
    for corner in ev_cfg.get("pvt_corners", []):
        c_puf = CustomSpicePUF(cfg, sanitized, seed=int(ev_cfg["chip_seed"]), vdd=corner["vdd"], temp=corner["temp"])
        pvt_results[corner["name"]] = float(
            np.mean(pypuf.metrics.similarity_data(pvt_sub.responses, c_puf.eval(pvt_sub.challenges)))
        )

    pvt_grid_summary = None
    grid_cfg = ev_cfg.get("pvt_grid")
    if grid_cfg and (grid_cfg.get("enabled", False) or args.pvt_chips is not None):
        pvt_grid_report = run_pvt_grid(
            cfg,
            sanitized,
            cfg_dir,
            results_dir,
            num_chips_override=args.pvt_chips,
            challenges_override=args.pvt_challenges,
        )
        pvt_grid_summary = {
            "total_corners": pvt_grid_report["total_corners"],
            "num_chips": pvt_grid_report["num_chips"],
            "zero_error_chip_rate": pvt_grid_report["zero_error_chip_rate"],
            "overall_reliability": pvt_grid_report["overall_reliability"],
            "worst_corner": pvt_grid_report["worst_corner"],
        }

    puf_type = str(cfg.get("puf_type", "strong")).lower()
    run_ml = bool(ev_cfg.get("run_ml_attack", puf_type == "strong"))
    ml_acc = None
    if run_ml and puf_type == "strong":
        split = int(len(crps) * float(ev_cfg.get("ml_train_fraction", 0.8)))
        if split >= 100 and (len(crps) - split) >= 1:
            ml_acc = run_lr_attack(crps[:split], crps[split:], epochs=int(ev_cfg.get("ml_epochs", 80)))

    summary = {
        "netlist_file": str(cir_path),
        "puf_type": puf_type,
        "readout_mode": str(cfg["readout"]["mode"]),
        "backend": backend,
        "n_bits": puf.challenge_length,
        "num_crps": len(crps),
        "simulation_seconds": round(sim_time, 3),
        "bias": round(bias, 4),
        "ones_fraction": round(ones_frac, 4),
        "uniqueness": round(uniqueness, 4),
        "inter_chip_hd": round(inter_hd, 4),
        "pvt_reliability": {k: round(v, 4) for k, v in pvt_results.items()},
        "pvt_grid_summary": pvt_grid_summary,
        "lr_attack_accuracy": None if ml_acc is None else round(ml_acc, 4),
    }
    (results_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")

    print("\n=== Simulation Summary ===")
    print(f"Netlist:          {cir_path.name} ({puf_type}, readout={cfg['readout']['mode']})")
    print(f"Backend:          {backend}")
    print(f"Bias:             {bias:+.4f} (ones={ones_frac:.2%})")
    print(f"Uniqueness:       {uniqueness:.4f} (inter-HD={inter_hd:.2%})")
    for name, val in pvt_results.items():
        print(f"PVT ({name}): {val:.2%}")
    if pvt_grid_summary is not None:
        print(
            f"PVT Grid ({pvt_grid_summary['total_corners']} corners x {pvt_grid_summary['num_chips']} chips): "
            f"zero-error chips={pvt_grid_summary['zero_error_chip_rate']:.2%}, "
            f"overall rel={pvt_grid_summary['overall_reliability']:.2%}"
        )
    if ml_acc is not None:
        print(f"LRAttack2021 Acc: {ml_acc:.2%}")
    elif puf_type != "strong":
        print("LRAttack2021:     skipped (puf_type != 'strong')")
    print(f"Saved summary ->  {results_dir / 'summary.json'}")


if __name__ == "__main__":
    main()
