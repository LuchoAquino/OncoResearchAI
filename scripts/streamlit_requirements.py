"""Genera app/requirements.txt para Streamlit Community Cloud a partir de uv.lock.

    uv run python scripts/streamlit_requirements.py         (make requirements)

Streamlit Cloud usa el archivo de dependencias junto al punto de entrada (app/) antes que el
uv.lock de la raíz, e instala con uv o pip sin elegir extras. Por eso se exporta el lock con el
extra `cpu` y torch se fija a la URL exacta de su rueda solo-CPU para Linux x86-64 y Python 3.12
(lo que corre Streamlit Cloud): así no se descargan los ~3 GB de librerías CUDA y no depende de
cómo trate índices extra. La CI comprueba que el archivo está al día con uv.lock.
"""

import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "app" / "requirements.txt"
WHEEL = re.compile(r"torch-[^/]+%2Bcpu-cp312-cp312-manylinux[^/]*_x86_64\.whl$")


def torch_wheel() -> str:
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    for pkg in lock["package"]:
        if pkg["name"] == "torch" and pkg["version"].endswith("+cpu"):
            for w in pkg.get("wheels", []):
                if WHEEL.search(w["url"]):
                    return w["url"]
    raise SystemExit("uv.lock no tiene la rueda de torch CPU para Linux x86-64 / cp312")


def main() -> None:
    exported = subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--extra",
            "cpu",
            "--no-hashes",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    lines = [ln for ln in exported.splitlines() if ln and not ln.startswith("torch==")]
    lines.append(f"torch @ {torch_wheel()}")
    header = (
        "# Generado por scripts/streamlit_requirements.py desde uv.lock: no editar a mano.\n"
        "# Dependencias de la app en Streamlit Community Cloud (Python 3.12, torch solo CPU).\n"
    )
    OUT.write_text(header + "\n".join(sorted(lines, key=str.lower)) + "\n")
    print(f"{OUT.relative_to(ROOT)}: {len(lines)} paquetes")


if __name__ == "__main__":
    main()
