#!/bin/bash
# TaskMaster — Script de inicialização
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo ""
echo "╔══════════════════════════════════════╗"
echo "║          TaskMaster                  ║"
echo "╚══════════════════════════════════════╝"
echo ""

if ! command -v python3 &>/dev/null; then
  echo "❌ Python 3 não encontrado."
  exit 1
fi

PYTHON=$(command -v python3)
echo "✔ Python: $($PYTHON --version)"

# Cria venv fora do Dropbox para evitar bug de symlink no macOS
VENV_DIR="$HOME/Library/Application Support/TaskMaster/.venv"
if [ ! -d "$VENV_DIR" ]; then
  echo "→ Criando ambiente virtual..."
  $PYTHON -m venv "$VENV_DIR"
fi

source "$VENV_DIR/bin/activate"

echo "→ Instalando dependências..."
pip install -q -r requirements.txt

echo ""
echo "✅ Pronto! Abrindo TaskMaster em http://localhost:5001"
echo "   Pressione Ctrl+C para encerrar."
echo ""

sleep 1.5 && open "http://localhost:5001" 2>/dev/null &

python3 app.py
