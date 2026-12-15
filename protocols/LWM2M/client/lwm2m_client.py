"""
    LwM2M client (emulator): performs the device side of an OMA LwM2M
    firmware-update flow over CoAP.
    / used by docker-compose.yaml & docker-compose.automated.yaml

    Sequence driven by the benchmark harness (one --file per run):

      1. POST  coap://lwm2m-server/rd?ep=...        registration
      2. POST  coap://lwm2m-server/update?file=...  benchmark trigger
      3. (server PUTs the Package URI to our /5/0/1)
      4. GET   <package uri>                        blockwise model pull
      5. PUT   /rd/1/5/0/3 = "2"                    report: Downloaded
      6. (server POSTs our /5/0/2 -- Update Execute)
      7. PUT   /rd/1/5/0/3 = "1"                    report: Update success

    Metrics recorded client-side: registration RTT, download duration,
    goodput, integrity (SHA-256 of the pulled object), retries.

    A failed download (e.g. ConRetransmitsExceeded under bursty loss, or a
    stalled blockwise transfer) is restarted like the CoAP client restarts its
    upload: up to MAX_ATTEMPTS attempts, the time is end to end, and a
    transfer that fails every attempt writes a failure row and exits 1.
"""
import argparse
import asyncio
import os
import sys
import time

import aiocoap
import aiocoap.resource as resource

from common.file_manager import get_file_path_input, output_directory_exists
from common.integrity_checker import sha256, compute_sha256_file
from common.resource_monitor import ResourceMonitor
from output.write_csv import write_to_file_lwm2m

SERVER = "lwm2m-server"

PROFILE = os.getenv("NETWORK_PROFILE", "")

# Same policy as the CoAP client (its MAX_RETRIES is also a count of
# attempts): 3 on every profile, 1 on NB-IoT where one attempt takes minutes.
MAX_ATTEMPTS = int(os.getenv("LWM2M_MAX_ATTEMPTS", "1" if PROFILE == "nbiot" else "3"))

# Per-attempt deadline = base + size / floor rate. The floors are about a
# third of the slowest download rate measured on each profile (2026-12-14
# sweep), so only a stalled transfer hits them: aiocoap's CON retransmission
# limit does not cover a blockwise reassembly that stops after a response.
ATTEMPT_BASE_TIMEOUT_S = 120
ATTEMPT_MIN_BPS = {
    "good": 30000, "iot": 7000, "mobile": 9000, "ltem": 14000,
    "harsh": 3000, "nbiot": 2500,
}
DEFAULT_MIN_BPS = 2500


def attempt_timeout(size_bytes: int) -> float:
    if os.getenv("LWM2M_ATTEMPT_TIMEOUT_S"):        # fixed override (tests)
        return float(os.environ["LWM2M_ATTEMPT_TIMEOUT_S"])
    min_bps = int(os.getenv("LWM2M_MIN_BPS", ATTEMPT_MIN_BPS.get(PROFILE, DEFAULT_MIN_BPS)))
    return ATTEMPT_BASE_TIMEOUT_S + size_bytes * 8 / min_bps


class DevicePackageUriResource(resource.Resource):
    """Object 5/0/1: server writes the firmware package URI here."""

    def __init__(self, state):
        super().__init__()
        self.state = state

    async def render_put(self, request):
        self.state["package_uri"] = request.payload.decode(errors="replace")
        self.state["package_uri_event"].set()
        print(f"[device] Package URI set: {self.state['package_uri']}")
        return aiocoap.Message(code=aiocoap.CHANGED)


class DeviceExecuteResource(resource.Resource):
    """Object 5/0/2: server executes the update."""

    def __init__(self, state):
        super().__init__()
        self.state = state

    async def render_post(self, request):
        self.state["execute_event"].set()
        print("[device] Update executed")
        return aiocoap.Message(code=aiocoap.CHANGED)


async def register(context, endpoint_name):
    message = aiocoap.Message(
        code=aiocoap.POST,
        uri=f"coap://{SERVER}/rd?ep={endpoint_name}&lt=86400",
        payload=b"</3/0>,</5/0>",
    )
    t0 = time.perf_counter()
    response = await context.request(message).response
    latency = time.perf_counter() - t0
    if response.code != aiocoap.CREATED:
        raise RuntimeError(f"registration failed: {response.code}")
    location = "/".join(response.opt.location_path or ("rd", "?"))
    print(f"[device] Registered ({location}) in {latency:.4f}s")
    return latency


async def trigger_update(context, filename, checksum):
    message = aiocoap.Message(
        code=aiocoap.POST,
        uri=f"coap://{SERVER}/update?file={filename}&checksum={checksum}",
    )
    response = await context.request(message).response
    if not response.code.is_successful():
        raise RuntimeError(f"update trigger failed: {response.code}")


async def wait_for_package_uri(state, timeout=30) -> str:
    await asyncio.wait_for(state["package_uri_event"].wait(), timeout=timeout)
    return state["package_uri"]


async def download(package_uri: str, timeout: float) -> bytes:
    """One blockwise GET of the package, from its own client context.

    The device's server context on :5683 also receives the server's writes
    and Execute during the flow; pulling the blocks from a separate
    (ephemeral-port) context keeps those exchanges apart, and shutting the
    context down abandons any exchange a timed-out attempt left behind.
    """
    context = await aiocoap.Context.create_client_context()
    try:
        response = await asyncio.wait_for(
            context.request(aiocoap.Message(code=aiocoap.GET, uri=package_uri)).response,
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise TimeoutError(f"download stalled: no complete response after {timeout:.0f}s")
    finally:
        try:
            await asyncio.wait_for(context.shutdown(), timeout=10)
        except Exception as e:
            print(f"[device] client context shutdown: {e!r}")
    if response.code != aiocoap.CONTENT:
        raise RuntimeError(f"download failed: {response.code}")
    return response.payload


async def download_with_retries(package_uri: str, size_bytes: int):
    """(payload | None, end-to-end seconds, last attempt seconds, retries)."""
    timeout = attempt_timeout(size_bytes)
    retries = 0
    # End to end, as the device experiences it: failed attempts and the
    # back-off between them count. last_attempt is the successful attempt.
    t_start = time.perf_counter()
    for attempt in range(MAX_ATTEMPTS):
        t0 = time.perf_counter()
        try:
            payload = await download(package_uri, timeout)
            t_end = time.perf_counter()
            return payload, t_end - t_start, t_end - t0, retries
        except Exception as e:
            retries += 1
            more = attempt + 1 < MAX_ATTEMPTS
            print(f"  Attempt {attempt + 1} failed after {time.perf_counter() - t0:.1f}s: "
                  f"{e!r}.{' Retrying...' if more else ''}")
            if more:
                await asyncio.sleep(2 ** attempt)  # same back-off as CoAP
    return None, time.perf_counter() - t_start, None, retries


async def report_state(context, value: bytes):
    message = aiocoap.Message(
        code=aiocoap.PUT,
        uri=f"coap://{SERVER}/rd/1/5/0/3",
        payload=value,
    )
    response = await context.request(message).response
    if not response.code.is_successful():
        raise RuntimeError(f"state report failed: {response.code}")


async def run_flow(filename: str) -> bool:
    endpoint_name = "lwm2m-edge"

    state = {
        "package_uri": None,
        "package_uri_event": asyncio.Event(),
        "execute_event": asyncio.Event(),
    }

    # The server context serves our device objects on the well-known port
    # (server-initiated writes arrive there) and carries registration and
    # state reports, so the server knows us by this address. The firmware
    # pull uses its own client context (see download()).
    site = resource.Site()
    site.add_resource(["5", "0", "1"], DevicePackageUriResource(state))
    site.add_resource(["5", "0", "2"], DeviceExecuteResource(state))
    context = await aiocoap.Context.create_server_context(
        site, bind=("0.0.0.0", 5683)
    )

    try:
        # 1. Register with the LwM2M server.
        reg_latency = await register(context, endpoint_name)

        # 2. Kick off the update flow for this file.
        filepath = get_file_path_input(filename)
        size_bytes = os.path.getsize(filepath)
        checksum = compute_sha256_file(filepath)
        await trigger_update(context, filename, checksum)

        # 3-4. Receive Package URI, then pull the object blockwise.
        package_uri = await wait_for_package_uri(state)
        monitor = ResourceMonitor(sample_interval=0.01)
        monitor.start()
        payload, download_duration, last_attempt, retries = \
            await download_with_retries(package_uri, size_bytes)
        resource_stats = monitor.stop()

        common = {
            "protocol": "lwm2m",
            "side": "client",
            "latency": f"{reg_latency:.4f}",
            "avg_cpu_usage": f"{resource_stats['avg_cpu_pct']:.2f}%",
            "peak_ram_usage": f"{resource_stats['peak_rss_mb']:.2f} MB",
            "sample_count": resource_stats["sample_count"],
            "retries": retries,
        }

        if payload is None:
            print(f"\n--- LwM2M transfer FAILED: {filename} after {MAX_ATTEMPTS} "
                  f"attempt(s), {download_duration:.1f}s ---")
            # Tell the server the download failed (OMA Update Result 9,
            # "firmware update failed") so it ends this update flow.
            try:
                await asyncio.wait_for(report_state(context, b"9"), timeout=60)
            except Exception as e:
                print(f"[device] failure report not delivered: {e!r}")
            # Record the failure so it is visible in the CSV, and exit 1 so
            # the harness logs it in transfer_failures.csv.
            write_to_file_lwm2m([{
                **common,
                "file_size": f"{size_bytes / (1024 * 1024):.6f}",
                "download_duration": "X",
                "goodput_mbps": "X",
                "integrity_ok": False,
                "last_attempt_s": "X",
            }])
            return False

        file_size_mb = len(payload) / (1024 * 1024)
        goodput_mbps = (len(payload) * 8) / (download_duration * 1_000_000)
        integrity_ok = sha256(payload) == checksum

        # 5. Report Downloaded (object 5/0/3 state 2).
        await report_state(context, b"2")

        # 6. Wait for the server's Update Execute on /5/0/2.
        await asyncio.wait_for(state["execute_event"].wait(), timeout=300)

        # 7. Report final result (object 5/0/3 result 1 = success).
        await report_state(context, b"1" if integrity_ok else b"5")

        print(f"\n--- LwM2M transfer done: {filename} "
              f"({file_size_mb:.2f} MB, {download_duration:.2f}s, retries={retries}, "
              f"integrity_ok={integrity_ok}) ---")

        write_to_file_lwm2m([{
            **common,
            "file_size": f"{file_size_mb:.6f}",
            "download_duration": f"{download_duration:.4f}",
            "goodput_mbps": f"{goodput_mbps:.3f}",
            "integrity_ok": integrity_ok,
            "last_attempt_s": f"{last_attempt:.4f}",
        }])
        return integrity_ok
    finally:
        await context.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", required=True)
    args = parser.parse_args()

    output_directory_exists()

    if not os.path.isfile(get_file_path_input(args.file)):
        print(f"File {args.file} not found.")
        sys.exit(1)

    raise SystemExit(0 if asyncio.run(run_flow(args.file)) else 1)
