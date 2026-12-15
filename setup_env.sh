#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_DIR="${VENV_DIR:-.venv}"

echo "[1/4] Creating virtual environment at ${VENV_DIR} using ${PYTHON_BIN}..."
"${PYTHON_BIN}" -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/python" -m pip install --upgrade pip

echo "[2/4] Installing PySpice, numerical dependencies, and pytest..."
"${VENV_DIR}/bin/pip" install "PySpice>=1.5" "numpy>=1.24" "scipy>=1.10" "more-itertools>=10.0" "memory-profiler>=0.61" "pytest>=8.0"

echo "[3/4] Installing pypuf==3.2.1 and TensorFlow..."
if ! "${VENV_DIR}/bin/pip" install "pypuf==3.2.1"; then
  echo "Standard pypuf install hit legacy tensorflow~=2.4.0 constraint; installing pypuf==3.2.1 (--no-deps) + modern tensorflow..."
  "${VENV_DIR}/bin/pip" install --no-deps "pypuf==3.2.1"
  "${VENV_DIR}/bin/pip" install "tensorflow>=2.15"
fi

echo "[4/4] Checking NGSPICE availability..."
if command -v ngspice >/dev/null 2>&1; then
  ngspice --version | head -n 4
else
  echo "WARNING: ngspice CLI not found on PATH."
  echo "  macOS:  brew install ngspice libngspice"
  echo "  Ubuntu: sudo apt-get install ngspice libngspice0"
fi

echo "Setup complete! Activate with: source ${VENV_DIR}/bin/activate"
