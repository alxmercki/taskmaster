#!/bin/bash
# ─────────────────────────────────────────────────────────────
#  TaskMaster — Script de inicialização
#  Execute com: bash run.sh
# ─────────────────────────────────────────────────────────────

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo ""
echo "╔══════════════════════════════════════╗"
echo "║          TaskMaster 🚀               ║"
echo "╚══════════════════════════════════════╝"
echo ""

# Verifica Python
if ! command -v python3 &>/dev/null; then
  echo "❌ Python 3 não encontrado. Instale em: https://www.python.org"
  exit 1
fi

PYTHON=$(command -v python3)
echo "✔ Python: $($PYTHON --version)"

# Cria venv se não existir
if [ ! -d ".venv" ]; then
  echo "→ Criando ambiente virtual..."
  $PYTHON -m venv .venv
fi

# Ativa venv
source .venv/bin/activate

# Instala dependências
echo "→ Instalando dependências..."
pip install -q -r requirements.txt

echo ""
echo "✅ Pronto! Abrindo TaskMaster em http://localhost:5001"
echo "   Pressione Ctrl+C para encerrar."
echo ""

# Tenta abrir o navegador em background
sleep 1.5 && open "http://localhost:5001" 2>/dev/null &

# Inicia o app
python3 app.py
