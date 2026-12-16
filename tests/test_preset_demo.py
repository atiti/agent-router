"""Keep the terminal in the README reproducible without pinning a model name."""

import runpy
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]


def test_demo_matches_local_router(capsys):
    runpy.run_path(str(ROOT / "examples/presets/preview.py"), run_name="__main__")
    output = [line.split() for line in capsys.readouterr().out.splitlines() if line]

    image = ElementTree.parse(ROOT / "assets/terminal-demo.svg")
    lines = [
        "".join(node.itertext()).split()
        for node in image.iter("{http://www.w3.org/2000/svg}text")
    ]
    command = "uv run --locked examples/presets/preview.py".split()
    assert lines[lines.index(command) + 1:] == output
    assert output[-2:] == [["Developer", "SMART", "SMART"], ["Business", "SMART", "FAST"]]
