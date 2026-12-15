# `spice-puf-simulator` — Netlist-Agnostic SPICE PUF Simulator

A generalized, transistor-level **Physically Unclonable Function (PUF)** simulation framework bridging **NGSPICE** (via **PySpice**) with **`pypuf`**.

Drop in **any custom `.cir` netlist** (Arbiter, Ring Oscillator, Configurable RO, 6T SRAM, Butterfly, or your own novel topology), configure how challenges, process mismatch, and readouts map in [`config.json`](config.json), and run [`simulate.py`](simulate.py).

There are **no hardcoded PUF circuits** inside [`simulate.py`](simulate.py).

---

## Repository Structure

```text
spice-puf-simulator/
├── .github/workflows/ci.yml   # GitHub Actions CI (NGSPICE + example validation + pytest)
├── .gitignore
├── LICENSE                    # MIT License
├── README.md
├── config.json                # Default challenge, mismatch, readout, PVT & evaluation config
├── custom_circuit.cir         # Placeholder skeleton (replace with your own .cir netlist)
├── docs/
│   └── RO_Examples_Guide.pdf  # Detailed guide to the Ring Oscillator PUF examples
├── examples/                  # Ready-to-run Arbiter, CRO, Classic RO, and 6T SRAM PUFs
│   ├── README.md
│   ├── arbiter/
│   ├── ro/
│   ├── ro_classic/
│   └── sram/
├── models/
│   └── tsmc_180nm.lib         # MOSIS TSMC 180 nm BSIM3v3 (CMOSN / CMOSP)
├── requirements.txt           # Python dependencies
├── setup_env.sh               # Automated virtual-env + dependency setup script
├── simulate.py                # Generic PySpice + pypuf simulation & evaluation engine
└── tests/
    └── test_engine.py         # Automated tests for all 3 readout modes, PVT grid & netlist injection
```

---

## How It Works

```mermaid
flowchart LR
    A["Your Custom .cir"] -->|"sanitize_netlist()<br/>(strips .tran/.control/.end,<br/>resolves .include)"| C["render_netlist()"]
    B["config.json<br/>(challenge, mismatch, readout)"] --> C
    D["pypuf Challenges {-1, 1}^n"] -->|"(1 - c) // 2"| C
    C -->|"ProcessPoolExecutor<br/>(ngspice-shared / subprocess)"| E["NGSPICE Transient Sim"]
    E -->|"voltage / diff_voltage / freq_compare"| F["+1 / -1 Response"]
    F --> G["results/crps.npz"]
    G --> H["Architecture-Aware pypuf<br/>Bias • Uniqueness • PVT • LRAttack2021"]
    H --> I["results/summary.json"]
```

1. **Netlist Sanitization (`sanitize_netlist`):**
   - Pass any standalone NGSPICE `.cir` file that already has `.tran`, `.temp`, `.control ... .endc`, or `.end` — `simulate.py` strips simulation-control statements cleanly and resolves relative `.include` / `.lib` paths relative to your `.cir` file.
2. **Generic Mismatch Sampling (`sample_mismatch`):**
   - Reads the list under `mismatch.params` in `config.json` and samples Gaussian variations once per chip seed (`np.random.default_rng(seed)`).
   - Supports both additive (`"std"`) and multiplicative (`"rel_std"`) variation with optional `"min"` / `"max"` clamps.
   - Injects sampled values both as `.param <name>=<val>` (overriding any defaults in your `.cir`) and `{{<name>}}` placeholders.
3. **Generic Challenge Injection (`render_netlist`):**
   - Converts `pypuf`'s `{-1, 1}` challenge bits to `{0, 1}` via `(1 - c) // 2`.
   - **`mode: "dc_nodes"`**: Drives `c0, c1, ...` (configurable via `node_prefix`) to `0 V` or `VDD` automatically (plus complementary `cb0, cb1, ...` if `include_complement: true`), or substitutes `{{CHALLENGE_SOURCES}}` / `{{c0}}` / `{{c0_v}}` if present in your `.cir`.
   - **`mode: "params"`**: Injects `.param c0=0|1` (or `0|VDD` if `as_voltage: true`).
4. **Selectable Readout (`measure_readout`):**
   - **`voltage`**: Compares `V(node)` at end of transient (or `sample_time_ns`) against `threshold` (defaults to `vdd / 2`). Use for **Arbiter PUFs, single-ended latches**.
   - **`diff_voltage`**: Compares `V(node_pos) > V(node_neg)` at end of transient (or `sample_time_ns`). Use for **6T SRAM (`q` vs `qb`), Butterfly, Sense-Amp PUFs**.
   - **`freq_compare`**: Measures rising-edge frequencies of `V(node_a)` and `V(node_b)` after `settle_ns` via sub-timestep linear interpolation and returns `+1` if `freq_a > freq_b` else `-1`. Use for **Ring Oscillator (RO) / Configurable RO PUFs**.
5. **Architecture-Aware `pypuf` Evaluation:**
   - **All PUFs:** Computes **Bias** (`pypuf.metrics.bias_data`), **Uniqueness** (`pypuf.metrics.uniqueness_data` + pairwise inter-chip HD), and **PVT Reliability** (`pypuf.metrics.similarity_data`) across every corner in `pvt_corners`.
   - **Strong PUFs (`"puf_type": "strong"` and `"run_ml_attack": true`):** Also runs `pypuf.attack.LRAttack2021` on the cached CRPs. Set `"puf_type": "weak"` (e.g., SRAM / standard RO) to skip `LRAttack2021`.

---

## Getting Started

### 1. Install NGSPICE

- **macOS (Homebrew):**
  ```bash
  brew install ngspice libngspice
  ```
- **Ubuntu / Debian:**
  ```bash
  sudo apt-get update && sudo apt-get install -y ngspice libngspice0
  ```

### 2. Set Up Python Environment

Using the included setup script (handles `pypuf==3.2.1` + modern TensorFlow on Python 3.11+ / Apple Silicon):

```bash
./setup_env.sh
source .venv/bin/activate
```

Or manually:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install PySpice numpy scipy more-itertools memory-profiler pytest
pip install --no-deps pypuf==3.2.1
pip install tensorflow
```

### 3. Run Included Examples

See [`examples/README.md`](examples/README.md) and [`docs/RO_Examples_Guide.pdf`](docs/RO_Examples_Guide.pdf) for detailed circuit descriptions.

```bash
# Quick 1-challenge validation across all 4 built-in architectures
python simulate.py --config examples/arbiter/config.json --validate
python simulate.py --config examples/ro/config.json --validate
python simulate.py --config examples/ro_classic/config.json --validate
python simulate.py --config examples/sram/config.json --validate

# Full CRP generation + security & PVT evaluation
python simulate.py --config examples/arbiter/config.json --out-dir examples/arbiter/results --overwrite
```

### 4. Plug In Your Custom `.cir` File

1. Place your `.cir` file in the repo (or anywhere and pass `--cir /path/to/my_puf.cir`).
2. Update [`config.json`](config.json) to match your circuit's challenge nodes/params, mismatch parameter names, and readout mode.
3. Verify **1 challenge** before running a full batch:
   ```bash
   python simulate.py --dump-netlist --cir my_puf.cir   # inspect rendered SPICE
   python simulate.py --validate --cir my_puf.cir       # run 1 transient & check readout
   ```
4. Run full CRP generation + security evaluation:
   ```bash
   python simulate.py --cir my_puf.cir --overwrite
   ```

---

## `config.json` Recipes by Architecture

### Recipe A: Voltage-Latched PUF (e.g., Arbiter / Delay PUF)
```json
"puf_type": "strong",
"challenge": { "mode": "dc_nodes", "node_prefix": "c", "auto_inject": true },
"readout": { "mode": "voltage", "node": "puf_out" }
```

### Recipe B: Differential Latch / Memory PUF (e.g., 6T SRAM / Butterfly PUF)
```json
"puf_type": "weak",
"readout": { "mode": "diff_voltage", "node_pos": "q", "node_neg": "qb" }
```
*(In your `.cir`, ramp `Vdd` with `PWL(0 0 0.2n {VDD})` so power-up metastability resolves cleanly into `q` vs. `qb`.)*

### Recipe C: Oscillating PUF (e.g., Ring Oscillator / Configurable RO PUF)
```json
"puf_type": "weak",
"tran_step_ps": 5.0,
"tran_end_ns": 5.0,
"readout": { "mode": "freq_compare", "node_a": "ro_a", "node_b": "ro_b", "settle_ns": 0.3 }
```

### Mismatch Parameter Options (`mismatch.params`)
Each entry supports:
- `"prefix"`: Parameter base name (e.g., `"dvth"` -> `.param dvth0=...`, `dvth1=...`, or `"dv_a"` with `"indexed": false` -> `.param dv_a=...`).
- `"count"`: How many parameters to sample per chip seed.
- `"mean"`, `"std"` (additive $\mathcal{N}(\text{mean}, \text{std}^2)$) or `"rel_std"` (multiplicative $\mathcal{N}(\text{mean}, (\text{mean}\cdot\text{rel\_std})^2)$).
- `"min"`, `"max"`: Optional safety clamps (useful for transistor widths `w`).

---

## 45-Corner PVT Grid Analysis (`Process x Vdd x Temp`)

To test whether each Monte-Carlo chip produces the exact same bits across all `5 process x 3 Vdd x 3 Temp = 45` corners (without modifying your base `.lib` model file), enable `evaluation.pvt_grid` in `config.json` or pass `--pvt-only`:

```bash
# Run full 45-corner sweep (uses num_chips & challenges_per_chip from config.json)
python simulate.py --config examples/sram/config.json --out-dir examples/sram/results --pvt-only

# Scale to 1000 chips x 45 corners
python simulate.py --config examples/sram/config.json --out-dir examples/sram/results --pvt-only --pvt-chips 1000 --pvt-challenges 1
```

In `config.json` under `evaluation.pvt_grid`:
```json
"pvt_grid": {
  "enabled": true,
  "num_chips": 100,
  "challenges_per_chip": 4,
  "nominal_corner": { "process": "tt", "vdd": 1.8, "temp": 27.0 },
  "temps": [-40.0, 27.0, 125.0],
  "vdds": [1.62, 1.8, 1.98],
  "process_corners": {
    "tt": { "nmos_dvth0":  0.0,   "pmos_dvth0":  0.0,   "nmos_u0_scale": 1.00, "pmos_u0_scale": 1.00 },
    "ff": { "nmos_dvth0": -0.045, "pmos_dvth0":  0.045, "nmos_u0_scale": 1.10, "pmos_u0_scale": 1.10 },
    "ss": { "nmos_dvth0":  0.045, "pmos_dvth0": -0.045, "nmos_u0_scale": 0.90, "pmos_u0_scale": 0.90 },
    "sf": { "nmos_dvth0":  0.045, "pmos_dvth0":  0.045, "nmos_u0_scale": 0.90, "pmos_u0_scale": 1.10 },
    "fs": { "nmos_dvth0": -0.045, "pmos_dvth0": -0.045, "nmos_u0_scale": 1.10, "pmos_u0_scale": 0.90 }
  }
}
```
- **Foundry corner files:** Instead of synthetic `VTH0`/`U0` shifting from a single `TT` model card, any corner in `process_corners` may point directly to a corner library file via `"model_file": "path/to/ff.lib"`.
- **Generated reports:** `pvt_report.json` (zero-error chip count across all 45 corners, overall reliability/BER, worst corner, nominal inter-chip HD), `pvt_corners.csv` (all 45 corners sorted worst-first), and `pvt_matrix.npz` (raw `(45, num_chips, challenges_per_chip)` array).

---

## Running Tests

```bash
pytest -v
```

---

## License

Released under the [MIT License](LICENSE).
