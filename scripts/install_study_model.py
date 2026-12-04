"""Install the pinned multilingual encoder used by the Windows study notebook."""

import hashlib
import shutil
import tempfile
import urllib.request
from pathlib import Path

REVISION = "2c4055b12046f11709e9df2c122e59ffbdc2f900"
MODEL_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "study-models" / REVISION
BASE_URL = f"https://huggingface.co/Xenova/paraphrase-multilingual-MiniLM-L12-v2/resolve/{REVISION}"
FILES = {
    "tokenizer.json": "b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441",
    "onnx/model_quantized.onnx": "66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc",
}


def install(model_dir=MODEL_DIR, base_url=BASE_URL, files=FILES):
    model_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=model_dir) as staging:
        for remote, expected in files.items():
            target = model_dir / Path(remote).name
            if target.exists():
                with target.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() == expected:
                        continue
            temporary = Path(staging) / target.name
            with urllib.request.urlopen(f"{base_url}/{remote}", timeout=60) as response:
                with temporary.open("wb") as output:
                    shutil.copyfileobj(response, output)
            with temporary.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Digest mismatch for {target.name}")
            temporary.replace(target)
    print(model_dir)


if __name__ == "__main__":
    install()
