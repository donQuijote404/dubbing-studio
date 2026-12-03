#!/bin/bash
# Chạy Dubbing Studio trên macOS (bấm đúp file này trong Finder, hoặc chạy trong Terminal).
cd "$(dirname "$0")"
PY="${PYTHON:-$HOME/.local/share/uv/python/cpython-3.10.22-macos-aarch64-none/bin/python3}"
if [ ! -x .venv-mac/bin/python ]; then
  echo "Lần đầu chạy: tạo môi trường và cài thư viện..."
  "$PY" -m venv .venv-mac || { echo "[LỖI] Cần Python có tkinter (đặt biến PYTHON=...)"; exit 1; }
  .venv-mac/bin/pip install -q -r requirements.txt imageio-ffmpeg || exit 1
fi
# Không có ffmpeg trong PATH -> dùng ffmpeg đi kèm gói imageio-ffmpeg
if ! command -v ffmpeg >/dev/null 2>&1; then
  FF="$(.venv-mac/bin/python -c 'import imageio_ffmpeg as i; print(i.get_ffmpeg_exe())')"
  ln -sf "$FF" .venv-mac/bin/ffmpeg
fi
export PATH="$PWD/.venv-mac/bin:$PATH"
exec .venv-mac/bin/python dubbing_app.py
