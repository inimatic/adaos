from __future__ import annotations

from functools import lru_cache
import hashlib
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from filelock import FileLock


ASR = "gigaam-v4-e2e-rnnt-Q8_0.gguf"
DIAR = "Nemotron-3-Diarization-Q8_0.gguf"
WHISPER = "whisper-large-v3-Q5_K_M.gguf"
PROFILE = "gigaam-v4-nemotron3-q8-cpu-v1"
WHISPER_PROFILE = "whisper-large-v3-nemotron3-cpu-v1"
PROFILES = {
    PROFILE: ("GigaAM v4 E2E RNN-T · GGUF Q8_0", ASR),
    WHISPER_PROFILE: ("Whisper large-v3 · GGUF Q5_K_M", WHISPER),
}
MODELS = {
    ASR: (
        "https://huggingface.co/handy-computer/gigaam-v4-e2e-rnnt-gguf/resolve/"
        "442d9ac7b0e71f6db48ad8021600a51bf48509c8/" + ASR,
        "debd6179b9948beba5c60c0944285e577f732610dd50dee1233884e4b46e3e29",
    ),
    DIAR: (
        "https://huggingface.co/handy-computer/Nemotron-3-Diarization-gguf/resolve/"
        "dfb4385f5adcd8a108821404b787dbf3835b4590/" + DIAR,
        "8bb6dbb3de10c94f2b413e83e0219f6a7c4a86e3a9be3074e2b46e17b9770028",
    ),
}


@lru_cache(maxsize=16)
def _file_digest(file: Path, size: int, modified_ns: int) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_models(directory: Path, profile: str = PROFILE) -> None:
    if profile not in PROFILES:
        raise ValueError("Профиль моделей не найден")
    _, recognition = PROFILES[profile]
    weights = {name: digest for name, (_, digest) in MODELS.items()}
    weights[WHISPER] = "6053d0fd69a0fd48b8fea5ea7a52b9e0cde389343566fa30e453a1b2b258dc38"
    for name in (recognition, DIAR):
        file = directory / name
        if not file.is_file():
            raise ValueError(f"Подготовьте веса {name} в каталоге моделей этого приложения")
        stat = file.stat()
        if _file_digest(file, stat.st_size, stat.st_mtime_ns) != weights[name]:
            raise ValueError(f"Контрольная сумма модели {name} отличается от ожидаемой")


def provision(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "provision.lock", timeout=30):
        for name, (url, digest) in MODELS.items():
            target = directory / name
            if target.is_file():
                stat = target.stat()
                if _file_digest(target, stat.st_size, stat.st_mtime_ns) == digest:
                    continue
            partial = None
            checksum = hashlib.sha256()
            try:
                with urlopen(url, timeout=60) as response, NamedTemporaryFile(dir=directory, delete=False) as staged:
                    partial = Path(staged.name)
                    while block := response.read(1024 * 1024):
                        checksum.update(block)
                        staged.write(block)
                if checksum.hexdigest() != digest:
                    raise ValueError(f"Скачанный файл {name} не прошёл проверку контрольной суммы")
                partial.replace(target)
            finally:
                if partial is not None:
                    partial.unlink(missing_ok=True)
