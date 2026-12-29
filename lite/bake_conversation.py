"""Install the pinned GigaEdge-LLM weights and both SDK configuration files."""
from urllib.parse import quote

from gigaedge_models import CONVERSATION, check, download, resources


def verify_manifest(files):
    if set(files) != {"meta.json", "model/config.yaml", "model/function_calling.gguf"}:
        raise ValueError("Unexpected GigaEdge-LLM manifest")


def bake(root=CONVERSATION):
    repo, revision, files = resources("function_calling")
    verify_manifest(files)
    for name, metadata in files.items():
        url = f"https://huggingface.co/{repo}/resolve/{revision}/function_calling/{quote(name)}"
        download(url, root / name, metadata, progress=lambda *_: None)
    if not check(root, files):
        raise ValueError("Invalid GigaEdge-LLM bundle")


if __name__ == "__main__":
    bake()
