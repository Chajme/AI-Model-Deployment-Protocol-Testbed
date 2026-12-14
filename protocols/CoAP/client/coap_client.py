import asyncio
import time
import os
from urllib.parse import urlparse

from aiocoap import Message, Context, PUT, GET

from common.file_manager import load_binary_files
from common.integrity_checker import sha256
from common.resource_monitor import ResourceMonitor
from output.write_csv import write_to_file_coap

DATA_DIR   = "/app/data"
SERVER_URI = "coap://coap-server/upload"
# A retry resends the WHOLE file. On NB-IoT one attempt already takes minutes,
# so only one retry is allowed there; failures are recorded, not hidden.
MAX_RETRIES = int(os.getenv("COAP_MAX_RETRIES",
                            "1" if os.getenv("NETWORK_PROFILE") == "nbiot" else "3"))


async def get_latency(context: Context, uri: str) -> float:
    """
    Measure a CoAP round trip using GET /.well-known/core — a standard
    discovery endpoint. The upload server does not expose a discovery
    document, so the answer is usually a 4.04, but the exchange still
    times one full CON request/response round trip, which is what the
    latency column records.
    """
    parsed = urlparse(uri)
    ping_uri = f"coap://{parsed.hostname}/.well-known/core"
    try:
        req = Message(code=GET, uri=ping_uri)
        t0 = time.perf_counter()
        await context.request(req).response
        return time.perf_counter() - t0
    except Exception:
        return 0.0


async def transfer_file(context: Context, filename: str) -> None:
    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.exists(filepath):
        print(f"File {filename} not found.")
        return

    # NOTE: aiocoap requires the full payload in memory to perform blockwise
    # transfers automatically. Unlike the HTTP client there is no streaming
    # path here — for very large files this will be the primary RAM cost.
    with open(filepath, "rb") as f:
        payload = f.read()

    file_size_bytes = len(payload)
    file_size_mb    = file_size_bytes / (1024 * 1024)
    print(f"\n--- CoAP Transfer: {filename} ({file_size_mb:.2f} MB) ---")

    checksum = sha256(payload)
    latency  = await get_latency(context, SERVER_URI)

    retries       = 0
    response      = None
    goodput_mbps  = 0.0
    transfer_time = 0.0
    last_attempt  = 0.0

    monitor = ResourceMonitor(sample_interval=0.01)
    monitor.start()

    # time_to_transfer is end to end, as the device experiences it: failed
    # attempts and the back-off between them count. last_attempt_s keeps the
    # duration of the successful attempt alone (equal when retries == 0).
    t_start = time.perf_counter()
    for attempt in range(MAX_RETRIES):
        try:
            request = Message(
                code=PUT,
                payload=payload,
                uri=f"{SERVER_URI}?file={filename}&checksum={checksum}",
            )
            t0       = time.perf_counter()
            response = await context.request(request).response
            t_end    = time.perf_counter()
            last_attempt  = max(t_end - t0, 0.001)
            transfer_time = max(t_end - t_start, 0.001)
            goodput_mbps  = (file_size_bytes * 8) / (transfer_time * 1_000_000)
            break
        except Exception as e:
            retries += 1
            print(f"  Attempt {attempt + 1} failed: {e}. Retrying...")
            if attempt + 1 < MAX_RETRIES:
                await asyncio.sleep(2 ** attempt)  # exponential back-off

    if response is None:
        print(f"  Transfer failed after {MAX_RETRIES} attempts.")
        resource_stats = monitor.stop()
        # Record the failure so it is visible in the CSV, and tell the
        # harness (non-zero exit) so it lands in transfer_failures.csv and the
        # pcap of a transfer that never completed is not analyzed as one.
        write_to_file_coap([{
            "protocol":        "coap",
            "file_size":       file_size_mb,
            "time_to_transfer": "X",
            "latency":         f"{latency:.4f}",
            "goodput_mbps":    "X",
            "integrity_ok":    False,
            "avg_cpu_usage":   f"{resource_stats['avg_cpu_pct']:.2f}%",
            "peak_ram_usage":  f"{resource_stats['peak_rss_mb']:.2f} MB",
            "sample_count":    resource_stats["sample_count"],
            "retries":         retries,
            "last_attempt_s":  "X",
        }])
        return False

    # integrity_ok relies on the server verifying the checksum query parameter
    # and returning 4.00 Bad Request on mismatch; 2.04 Changed means the server
    # confirmed the file was saved with a matching checksum.
    integrity_ok = response.code.is_successful()
    resource_stats = monitor.stop()

    print(f"Result: {response.code} | Time: {transfer_time:.2f}s | Retries: {retries}")
    print(f"Latency: {latency:.4f}s")

    write_to_file_coap([{
        "protocol":        "coap",
        "file_size":       file_size_mb,
        "time_to_transfer": f"{transfer_time:.3f}",
        "latency":         f"{latency:.4f}",
        "goodput_mbps":    f"{goodput_mbps:.3f}",
        "integrity_ok":    integrity_ok,
        "avg_cpu_usage":   f"{resource_stats['avg_cpu_pct']:.2f}%",
        "peak_ram_usage":  f"{resource_stats['peak_rss_mb']:.2f} MB",
        "sample_count":    resource_stats["sample_count"],
        "retries":         retries,
        "last_attempt_s":  f"{last_attempt:.3f}",
    }])

    await asyncio.sleep(3)
    return True


async def transfer_all_files(files: list[str] | None = None) -> bool:
    """Transfer every file; False if any of them failed."""
    if files is None:
        files = load_binary_files()
    if not files:
        print("No .bin files found.")
        return False
    context = await Context.create_client_context()
    ok = True
    for filename in files:
        if await transfer_file(context, filename) is not True:
            ok = False
    return ok


async def main(single_file: str | None = None) -> bool:
    await asyncio.sleep(5)  # Wait for the server container to spin up

    files = [single_file] if single_file else None
    ok = await transfer_all_files(files)

    # When driven per-file via `docker compose exec` the container stays alive
    # on its own, so we only need a short courtesy delay.
    keep_alive = 3 if single_file else 30
    print(f"\nTransfer complete. Keeping alive for {keep_alive} seconds.")
    await asyncio.sleep(keep_alive)
    return ok


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="CoAP blockwise PUT benchmark.")
    parser.add_argument(
        "--file",
        required=False,
        help="Transfer a single file (name in /app/data). Defaults to all .bin files.",
    )
    args = parser.parse_args()

    # Non-zero exit tells benchmark_manager the transfer failed, so it is
    # logged in transfer_failures.csv instead of looking like a success.
    raise SystemExit(0 if asyncio.run(main(args.file)) else 1)