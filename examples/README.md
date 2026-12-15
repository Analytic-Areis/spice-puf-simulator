# PUF Architecture Examples (Arbiter, RO, and SRAM)

Four ready-to-run examples demonstrating how **one generic engine** ([`../simulate.py`](../simulate.py)) simulates completely different PUF architectures purely from `.cir` + `config.json`:

| Example | Architecture | Readout Mode | `puf_type` | Run Command (from repo root) |
| :--- | :--- | :--- | :--- | :--- |
| [`arbiter/`](arbiter/) | 8-bit CMOS Arbiter PUF | `voltage` (`puf_out > Vdd/2`) | `strong` | `python simulate.py --config examples/arbiter/config.json --out-dir examples/arbiter/results --overwrite` |
| [`ro/`](ro/) | 4-bit Configurable RO PUF pair | `freq_compare` (`freq(ro_a) > freq(ro_b)`) | `weak` | `python simulate.py --config examples/ro/config.json --out-dir examples/ro/results --overwrite` |
| [`ro_classic/`](ro_classic/) | Classic 4-bit 2-bank RO PUF (2×4 ROs + 4:1 MUXes) | `freq_compare` (`freq(ro_a) > freq(ro_b)`) | `weak` | `python simulate.py --config examples/ro_classic/config.json --out-dir examples/ro_classic/results --overwrite` |
| [`sram/`](sram/) | 8-cell (3-bit) 6T SRAM PUF array | `diff_voltage` (`q_out > qb_out`) | `weak` | `python simulate.py --config examples/sram/config.json --out-dir examples/sram/results --overwrite` |

Quickly validate any example (1 transient run) before running the full batch:

```bash
python simulate.py --config examples/arbiter/config.json --validate
python simulate.py --config examples/ro/config.json --validate
python simulate.py --config examples/ro_classic/config.json --validate
python simulate.py --config examples/sram/config.json --validate
```
