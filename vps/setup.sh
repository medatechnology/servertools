#!/usr/bin/env bash
set -e

PROJECT_DIR="$PWD"
RUNNER_PATH="../deploy-tools.sh"

echo "1. Updating system packages and installing python3-venv & pip..."
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip

echo "2. Creating virtual environment at $PROJECT_DIR/.venv..."
python3 -m venv "$PROJECT_DIR/.venv"

echo "3. Installing requirements inside .venv..."
"$PROJECT_DIR/.venv/bin/pip" install --upgrade pip
"$PROJECT_DIR/.venv/bin/pip" install -r "$PROJECT_DIR/requirements-tui.txt"

echo "4. Generating $RUNNER_PATH..."
cat << EOF > "$RUNNER_PATH"
#!/bin/bash
#
source "$PROJECT_DIR/.venv/bin/activate"
exec "$PROJECT_DIR/.venv/bin/python" "$PROJECT_DIR/deploy-tools-tui.py" "\$@"
EOF

chmod +x "$RUNNER_PATH"

echo "Setup complete! You can now run your TUI using: $RUNNER_PATH"

