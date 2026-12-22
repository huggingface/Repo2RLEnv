"""Prepare two minimal Hugging Face Docker Space uploads without network access."""

import argparse
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA = HERE.parents[1] / "src/repo2rlenv/usage/schema.py"


def stage(output: Path) -> None:
    # Fresh directories only. Never upload a checkout, credentials, counters or logs.
    output.mkdir(parents=True, exist_ok=False)
    for role in ("collector", "dashboard"):
        dest = output / role
        dest.mkdir()
        for name in ("Dockerfile", "requirements.txt", "app.py", "store.py", "view.py"):
            shutil.copyfile(HERE / name, dest / name)
        shutil.copyfile(SCHEMA, dest / "schema.py")
        (dest / "README.md").write_text(
            f"---\ntitle: Repo2RLEnv usage {role}\nsdk: docker\napp_port: 7860\n---\n\n"
            "Aggregate usage counters for Repo2RLEnv. "
            "Set `REPO2RLENV_USAGE=0` before running Repo2RLEnv to disable reports.\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new staging directory")
    stage(parser.parse_args().output)
