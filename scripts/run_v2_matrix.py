"""
Run the v2 re-run matrix (docs/protocol-analysis-completion-plan.md, Phase 8).

Each profile is its own sweep id (v2-<profile>), so a crash only loses that
batch and the export can combine any subset:

    python scripts/run_v2_matrix.py --dry-run          # print the commands
    python scripts/run_v2_matrix.py                    # run everything (~15-25 h)
    python scripts/run_v2_matrix.py --profiles ltem nbiot --repeat 5
    python scripts/run_v2_matrix.py --skip-optional    # without mqtt-windowed

Then:
    python scripts/export_measurements.py --sweep-id v2-good v2-iot v2-mobile \
        v2-harsh v2-ltem v2-nbiot

Large sizes (--large): the sizes the main matrix leaves out (LARGE_MATRIX),
n = 3, one sweep id per profile (v2-<profile>-large), every transfer under a
6 h deadline. A transfer that misses the deadline is stopped and recorded as
failed; nothing is left out of the tables. Cheapest profiles run first.

    python scripts/run_v2_matrix.py --large --protocols coap --dry-run
    python scripts/run_v2_matrix.py --large --protocols coap
"""

import argparse
import os
import subprocess
import sys

TCP_PROTOCOLS = ["http", "http-get", "mqtt", "grpc", "amqp"]
BLOCK_PROTOCOLS = ["coap", "lwm2m"]
TLS_PROTOCOLS = ["http-get", "mqtt"]

# profile -> (sizes for TCP-based protocols, sizes for CoAP/LwM2M)
MATRIX = {
    "good":   ("250kb,1mb,5mb,20mb,50mb", "250kb,1mb,5mb"),
    "iot":    ("250kb,1mb,5mb", "250kb,1mb"),
    "mobile": ("250kb,1mb,5mb", "250kb,1mb"),
    "harsh":  ("250kb,1mb,5mb", "250kb,1mb"),
    "ltem":   ("250kb,1mb,5mb", "250kb,1mb"),
    "nbiot":  ("250kb,1mb", "250kb"),
}
# profile -> (missing sizes for TCP-based protocols, missing sizes for
# CoAP/LwM2M): everything up to 50 MB that MATRIX leaves out. Planned at
# n = 3 with a 6 h per-transfer deadline. Run so far: coap only.
LARGE_MATRIX = {
    "good":   ("", "20mb,50mb"),
    "ltem":   ("20mb,50mb", "5mb,20mb,50mb"),
    "mobile": ("20mb,50mb", "5mb,20mb,50mb"),
    "iot":    ("20mb,50mb", "5mb,20mb,50mb"),
    "harsh":  ("20mb,50mb", "5mb,20mb,50mb"),
    "nbiot":  ("5mb,20mb,50mb", "1mb,5mb,20mb,50mb"),
}
LARGE_REPEAT = 3
LARGE_DEADLINE_H = 6
TLS_PROFILES = ["good", "ltem", "nbiot"]
WINDOWED_PROFILES = ["good", "iot", "ltem"]


def commands(profiles, repeat, skip_optional):
    py = sys.executable
    for profile in profiles:
        tcp_sizes, block_sizes = MATRIX[profile]
        sweep = f"v2-{profile}"
        common = ["--profiles", profile, "--repeat", str(repeat), "--sweep-id", sweep, "--qos", "1"]
        yield [py, "runner.py", "--protocols", *TCP_PROTOCOLS, "--sizes", tcp_sizes, *common]
        yield [py, "runner.py", "--protocols", *BLOCK_PROTOCOLS, "--sizes", block_sizes, *common]
        if profile in TLS_PROFILES:
            yield [py, "runner.py", "--protocols", *TLS_PROTOCOLS, "--sizes", tcp_sizes,
                   "--tls", *common]
        if not skip_optional and profile in WINDOWED_PROFILES:
            yield [py, "runner.py", "--protocols", "mqtt-windowed", "--sizes", tcp_sizes, *common]


def large_commands(profiles, repeat, protocols, deadline_h):
    """Commands for the sizes MATRIX leaves out (LARGE_MATRIX), cheapest first."""
    py = sys.executable
    wanted = set(protocols) if protocols else None

    def pick(group):
        return [p for p in group if wanted is None or p in wanted]

    for profile in [p for p in LARGE_MATRIX if p in profiles]:
        tcp_sizes, block_sizes = LARGE_MATRIX[profile]
        common = ["--profiles", profile, "--repeat", str(repeat),
                  "--sweep-id", f"v2-{profile}-large", "--qos", "1",
                  "--deadline-h", f"{deadline_h:g}"]
        batches = [(pick(TCP_PROTOCOLS), tcp_sizes, []),
                   (pick(BLOCK_PROTOCOLS), block_sizes, [])]
        if profile in TLS_PROFILES:
            batches.append((pick(TLS_PROTOCOLS), tcp_sizes, ["--tls"]))
        for group, sizes, extra in batches:
            if group and sizes:
                yield [py, "runner.py", "--protocols", *group, "--sizes", sizes,
                       *extra, *common]


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profiles", nargs="+", choices=list(MATRIX), default=list(MATRIX))
    parser.add_argument("--repeat", type=int, default=None,
                        help=f"Repetitions (default: 5; with --large: {LARGE_REPEAT}).")
    parser.add_argument("--large", action="store_true",
                        help="Run the sizes the main matrix leaves out (LARGE_MATRIX).")
    parser.add_argument("--protocols", nargs="+", default=None,
                        choices=TCP_PROTOCOLS + BLOCK_PROTOCOLS,
                        help="With --large: only these protocols (default: all).")
    parser.add_argument("--deadline-h", type=float, default=LARGE_DEADLINE_H,
                        help=f"With --large: per-transfer deadline in hours "
                             f"(default {LARGE_DEADLINE_H}).")
    parser.add_argument("--skip-optional", action="store_true",
                        help="Leave out the optional mqtt-windowed rows.")
    parser.add_argument("--dry-run", action="store_true", help="Only print the commands.")
    args = parser.parse_args()

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    failed = []
    if args.protocols and not args.large:
        parser.error("--protocols is only supported with --large")
    if args.large:
        cmds = large_commands(args.profiles, args.repeat or LARGE_REPEAT,
                              args.protocols, args.deadline_h)
    else:
        cmds = commands(args.profiles, args.repeat or 5, args.skip_optional)
    for cmd in cmds:
        printable = " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd))
        print(f"\n>>> {printable}", flush=True)
        if args.dry_run:
            continue
        # runner.py exits non-zero when any combination failed; keep going so
        # one bad batch does not block the rest of the matrix.
        if subprocess.run(cmd, cwd=root).returncode != 0:
            failed.append(printable)

    if failed:
        print("\nBatches with failures (see their run directories):")
        for line in failed:
            print(f"  {line}")
        sys.exit(1)


if __name__ == "__main__":
    main()
