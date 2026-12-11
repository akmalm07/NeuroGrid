"""Bounded packaging and loopback transfer for public Granite proof envelopes."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import socket
import time
import zipfile

from neurogrid.proofs import granite_boundary as boundary, granite_layer as layer, granite_run as run

CHUNK = 1 << 20


def file_limits(request: dict, generated: int | None = None) -> dict[str, int]:
    limits = {"reply.json": run.JSON_LIMIT}
    positions = len(request["prompt"]) + (request["max_tokens"] if generated is None else generated) - 1
    for position in range(positions):
        limits[f"embeddings/p{position:02d}.bin"] = boundary.ROW_BYTES + 32 * boundary.DEPTH
        for index in range(layer.LAYERS):
            prefix = f"receipts/{run.unit(position, index)}"
            counts = layer.sizes(position, layer.BATCHED_PLAN)
            limits.update({f"{prefix}/{key}.bin": 8 * counts[key] for key in layer.STATE})
            for step in layer.BATCHED_PLAN:
                limits[f"{prefix}/{step.name}.proof"] = CHUNK - 1
                limits.update({f"{prefix}/{key}.bin": 8 * counts[key] for key in layer.stage_outputs(step)})
        if position >= len(request["prompt"]) - 1:
            prefix = f"receipts/{run.unit(position, None)}"
            limits[f"{prefix}/activation.bin"] = boundary.ROW_BYTES
            for step in boundary.PLAN:
                limits[f"{prefix}/{step.name}.proof"] = CHUNK - 1
                limits.update({f"{prefix}/{key}.bin": 8 * boundary.COUNTS[key] for key in layer.stage_outputs(step)})
    return limits


def package(public: Path, issued: Path, bundle: Path, output: Path) -> dict:
    _, request, _ = run.open_model(public, issued)
    reply = run.reply_tokens(request, run.json_at(bundle / "reply.json"))
    limits = file_limits(request, len(reply))
    started = time.perf_counter()
    artifacts = {}
    for name, limit in limits.items():
        source = bundle / name
        if not source.is_file():
            raise ValueError(f"Missing Granite proof artifact: {name}")
        size = source.stat().st_size
        if size > limit:
            raise ValueError(f"Invalid Granite proof artifact size: {name}")
        artifacts[name] = size
    total = sum(artifacts.values())
    if output.exists():
        raise FileExistsError(output)
    with TemporaryDirectory(prefix=".granite-package-", dir=output.parent) as scratch:
        staged = Path(scratch) / "envelope.zip"
        with zipfile.ZipFile(staged, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for name in sorted(artifacts):
                archive.write(bundle / name, name)
        if output.exists():
            raise FileExistsError(output)
        staged.rename(output)
    return {"phase": "granite_package", "seconds": time.perf_counter() - started,
            "uncompressed_bytes": total, "archive_bytes": output.stat().st_size}


def verify(binary: Path, public: Path, issued: Path, package_file: Path) -> dict:
    _, request, _ = run.open_model(public, issued)
    limits = file_limits(request)
    started = time.perf_counter()
    if package_file.stat().st_size > sum(limits.values()) + 512 * len(limits):
        raise ValueError("Oversized Granite proof envelope")
    with TemporaryDirectory() as scratch, zipfile.ZipFile(package_file) as archive:
        target = Path(scratch)
        seen = set()
        for entry in archive.infolist():
            name = entry.filename
            if name in seen or name not in limits or not 0 <= entry.file_size <= limits[name]:
                raise ValueError("Unexpected, duplicate or oversized Granite proof archive entry")
            seen.add(name)
            # Open each allowed filename ourselves. Do not use archive extraction
            # rules or accept file permissions and link metadata from the sender.
            file = target / name
            file.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, file.open("xb") as dest:
                shutil.copyfileobj(source, dest, CHUNK)
        reply = run.reply_tokens(request, run.json_at(target / "reply.json"))
        if seen != set(file_limits(request, len(reply))):
            raise ValueError("Granite proof archive differs from the requested transcript layout")
        extraction = time.perf_counter() - started
        result = run.verify(binary, public, issued, target)
    return result | {"unpack_seconds": extraction, "archive_bytes": package_file.stat().st_size}


def loopback(package_file: Path) -> dict:
    """Measure TCP payload transfer on this host without using the disk on receive."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server, ThreadPoolExecutor(1) as executor:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(60)

        def receive():
            with server.accept()[0] as connection:
                connection.settimeout(60)
                received = sha256()
                count = 0
                while data := connection.recv(CHUNK):
                    received.update(data)
                    count += len(data)
                return count, received.digest()

        started = time.perf_counter()
        future = executor.submit(receive)
        sent = sha256()
        with socket.create_connection(server.getsockname(), timeout=60) as connection, package_file.open("rb") as file:
            while data := file.read(CHUNK):
                connection.sendall(data)
                sent.update(data)
            connection.shutdown(socket.SHUT_WR)
        size, fingerprint = future.result()
    if size != package_file.stat().st_size or fingerprint != sent.digest():
        raise ValueError("Loopback transfer did not preserve the proof envelope")
    return {"phase": "granite_tcp_loopback", "bytes": size, "seconds": time.perf_counter() - started}
